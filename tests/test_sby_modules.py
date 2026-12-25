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

"""Check that every SymbiYosys config reads the design modules that it can need.

A generate block guarded by an off-by-default build switch such as
`if (riscv_pkg::VectorBf16Rolling)` is empty with the default build switches. A
config that leaves out a module inside it still works, and stops at an unknown
module once somebody turns the switch on. No CI job runs the configs in the
subfolders, so one of those can miss any module unnoticed.

This test reads the sources as text, with the headers that they include, and
runs no tool. Each design that a script builds needs the file of a design module
if a file that it reads has an instance of the module

- in a generate block that a setting of the build switches can turn on, or
- outside generate blocks, in a module that the top contains with such a setting.

A design does not need the file if

- a file that it reads defines a module of the same name, as a stand-in,
- its script takes the instance out with `delete t:NAME` before the design is
  checked. `delete` sees only modules that are elaborated: `read` leaves that to
  the next `hierarchy` or `prep`, while `read_verilog` and `read_slang` do it
  at once,
- the reads of the packages set the switches so that the block is off, or
- a parameter or a genvar decides whether the instance exists. A constant that a
  module defines for itself counts as a parameter.

`--blackboxed-module` does not make a file unnecessary. `read_slang` stops at an
unknown module even if it is blackboxed, or inside a module that is.

A switch that the read of its package leaves unset can be given any value. The
test follows conditions made of package constants with `!`, comparisons, `&&`,
`||` and parentheses, and counts a package constant that it cannot evaluate as
possibly set. As a check of the text it does not follow choices that a module
parameter or a genvar makes, constants that a module imports without their
package name, instances that a macro builds or headers that a script generates.
"""

import operator
import os
import re
from bisect import bisect_right
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from functools import cache
from pathlib import Path

import pytest

import sby_config

# Configs in these folders name their files relative to formal/.
LOCAL_CONFIG_FOLDERS = {"investigations", "standalone"}
# Files that a script reads or that one of them includes.
HDL_SUFFIXES = (".sv", ".svh", ".v", ".vh")
# Commands that read, elaborate or remove modules, or run another script.
COMMANDS = re.compile(
    r"\s*(?:read|read_verilog|read_slang|verilog_defines|design|hierarchy|prep"
    r"|delete|script)\s"
)
# The formatter starts every module and every instance on its own line.
LINE_START = r"\n[ \t]*(?:\(\*[^\n]*\*\)\s*)?"
DECLARATION = re.compile(LINE_START + r"(module|package)\s+(?:automatic\s+)?(\w+)")
INSTANCE = re.compile(LINE_START + r"(\w+)\s+(?:#\s*\(|\w+\s*(?:\[[^\]]*\]\s*)?\()")
# A comment, a string or a directive. A `define also yields the rest of its line.
DIRECTIVE = re.compile(
    r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"'
    r'|`(?:include\b(?:\s|/\*.*?\*/|//[^\n]*\n)*"([^"\n]+)"'
    r"|(define)\s+(\w+)(?=([^\n]*))"
    r"|(undef|ifdef|ifndef|elsif)\s+(\w+)|(else|endif)\b)",
    re.DOTALL,
)
# A word that opens, closes or guards a block, or the module name of an instance.
WORD = re.compile(
    r"\b(?:(module|if|else|begin|end|case[xz]?|endcase)\b"
    r"|(\w+)(?=\s*#\s*\(|\s+\w+\s*(?:\[[^\]]*\]\s*)?\())"
)
CONSTANT = re.compile(r"\blocalparam\b[^;=]*?\b(\w+)\s*=([^;]*);")
# A name in an expression, but not a literal such as 1'b0 or a cast such as int'(x).
NAME = re.compile(r"(?<![\w'])(?:\w+::)?[A-Za-z_]\w*\b(?!')")
# The pieces of an expression: an operator, a literal, a name or anything else.
TOKEN = re.compile(
    r"\s*(&&|\|\||[=!<>]=|\d*'[sS]?[bodhBODH][0-9a-fA-F_]+|'[01]|`?(?:\w+::)?\w+|\S)"
)
LITERAL = re.compile(r"(?:\d*'[sS]?([bodhBODH])?)?([0-9a-fA-F_]+)")

COMPARISONS = {
    "==": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}

# Every value that an expression can have. None stands for one that is unknown.
Values = frozenset[int | None]
UNKNOWN: Values = frozenset({None})
# A switch that is not set can be 0, 1 or anything else.
OPEN: Values = frozenset({0, 1, None})

# The names and values of the macros that are defined.
Macros = tuple[tuple[str, str], ...]
# The macros that a piece of a file needs: each name and whether it is defined.
Ifdefs = tuple[tuple[str, bool], ...]
# The conditions around an instance: whether each one is negated, and its text.
Guard = tuple[tuple[bool, str], ...]
# The name of an instantiated module and the conditions around it.
Instance = tuple[str, Guard]
# Instances that `delete` took out of a design: patterns for the module that holds
# them and for their own module, and which of the reads it could see.
Omission = tuple[str, str, frozenset[int]]


@dataclass(frozen=True)
class Read:
    """A source file, with what it includes, as one design reads it."""

    # For each package that it declares, the macros that were defined before.
    packages: dict[str, Macros]
    # The text without comments and inactive branches, and its modules.
    text: str
    module_names: frozenset[str]


# The reads that an elaboration has, its top and what it leaves out.
Elaboration = tuple[tuple[Read, ...], str, tuple[Omission, ...]]


@dataclass(frozen=True)
class Design:
    """What a script has read into one design and taken out of it."""

    reads: tuple[Read, ...] = ()
    # The reads whose modules Yosys has not elaborated yet.
    deferred: frozenset[int] = frozenset()
    # Macros that later reads of the Verilog frontend start with, defined by
    # commands or by the files that it has read.
    persistent: Macros = ()
    left_out: tuple[Omission, ...] = ()
    # Tops that nothing has stopped at yet.
    tops: tuple[str, ...] = ()

    def elaborations(self) -> Iterator[Elaboration]:
        """Return each top with what the design holds now."""
        for top in self.tops:
            yield self.reads, top, self.left_out


@cache
def _text(path: str) -> str:
    """Return a source file with a line break before its first line."""
    return "\n" + sby_config.read_checked_text(Path(path))


@cache
def _pieces(path: str) -> tuple[tuple[str, str, str, str], ...]:
    """Split a source file at its directives and drop its comments and strings.

    Each piece is the text before a directive, the directive, the macro or file
    that it names, and the value of a `define.
    """
    text = _text(path)
    pieces = []
    position = 0
    for match in DIRECTIVE.finditer(text):
        header, define, macro, value, keyword, name, branch = match.groups()
        pieces.append(
            (
                text[position : match.start()],
                "include" if header else define or keyword or branch or "",
                header or macro or name or "",
                re.split(r"//|/\*", value or "")[0].strip(),
            )
        )
        position = match.end()
    pieces.append((text[position:], "", "", ""))
    return tuple(pieces)


@cache
def _declarations(text: str) -> tuple[frozenset[str], frozenset[str]]:
    """Name the modules and the packages that a text declares."""
    found = DECLARATION.findall(text)
    modules = frozenset(name for kind, name in found if kind == "module")
    return modules, frozenset(name for kind, name in found if kind == "package")


def _expand(
    name: str,
    files: dict[str, str],
    scope: dict[str, str],
    kept: dict[str, str],
    entered: list[tuple[str, Macros]],
    ancestors: frozenset[tuple[str, Macros]] = frozenset(),
) -> Iterator[str]:
    """Yield the active text of a file, with each file that it includes in place.

    A `define or an `undef changes the scope for the text and the files after it,
    and also `kept`, the defines that the Verilog frontend carries to later reads.
    Each file that is entered is noted with the scope before it.
    """
    state = (name, tuple(sorted(scope.items())))
    if state in ancestors:
        return
    ancestors |= {state}
    entered.append((files[name], state[1]))
    active = True
    branches: list[tuple[bool, bool]] = []
    for text, keyword, argument, value in _pieces(files[name]):
        if active:
            yield text
        if keyword in ("ifdef", "ifndef"):
            taken = (argument in scope) == (keyword == "ifdef")
            branches.append((active, taken))
            active = active and taken
        elif keyword in ("elsif", "else"):
            parent, taken = branches[-1]
            matches = keyword == "else" or argument in scope
            active = parent and not taken and matches
            branches[-1] = parent, taken or matches
        elif keyword == "endif":
            active, _ = branches.pop()
        elif active and keyword == "include" and argument in files:
            yield from _expand(argument, files, scope, kept, entered, ancestors)
        elif active and keyword == "define":
            scope[argument] = kept[argument] = value
        elif active and keyword == "undef":
            scope.pop(argument, None)
            kept.pop(argument, None)


def _read(
    names: Iterable[str],
    files: dict[str, str],
    macros: dict[str, str],
    kept: dict[str, str],
    shared: bool,
) -> Iterator[Read]:
    """Read source files, each with what it includes."""
    for name in names:
        if name not in files:
            continue
        # Slang gets --single-unit, so its files share the macros they define. The
        # Verilog frontend starts each file with what is defined by then.
        scope = macros if shared else {**kept, **macros}
        entered: list[tuple[str, Macros]] = []
        text = " ".join(_expand(name, files, scope, kept, entered))
        modules, declared = _declarations(text)
        packages: dict[str, Macros] = {}
        for path, before in entered:
            for package in _declarations(_text(path))[1] & declared:
                packages.setdefault(package, before)
        yield Read(packages, text, modules)


def _set_macros(words: Iterable[str], macros: dict[str, str]) -> None:
    """Apply the -D and -U options of a command to the macros."""
    options = iter(words)
    for word in options:
        if word in ("-D", "-U"):
            word += next(options)
        if word.startswith("-D"):
            name, equals, value = word[2:].partition("=")
            macros[name] = value if equals else "1"
        elif word.startswith("-U"):
            macros.pop(word[2:], None)


def _deleted(words: tuple[str, ...], reads: frozenset[int]) -> Iterator[Omission]:
    """Return the instances that a delete command takes out of those reads.

    A port flag selects no cells, and a set operator can shrink a selection.
    """
    if any(word.startswith("-") or "%" in word for word in words[1:]):
        return
    for word in words[1:]:
        if match := re.fullmatch(r"(?:([^/]+)/)?t:([^/]+)", word):
            yield match[1] or "*", match[2], reads


def _designs(
    commands: Iterable[sby_config.ParsedCommand], files: dict[str, str]
) -> Iterator[Elaboration]:
    """Return what each elaboration of a script has to find."""
    design = Design()
    saved: dict[str, Design] = {}
    for command in commands:
        form, words = command.form.id, command.args
        tops = [name for flag, name in zip(words, words[1:]) if flag.endswith("-top")]
        if form in ("read_define", "verilog_defines"):
            options = words[1:]
            if form == "read_define":
                options = tuple(f"-D{word}" for word in words[2:])
            macros = dict(design.persistent)
            _set_macros(options, macros)
            design = replace(design, persistent=tuple(macros.items()))
        elif form in ("design_reset", "design_stash", "design_load"):
            # The design ends here, so nothing can take more out of it.
            yield from design.elaborations()
            if form == "design_stash":
                saved[words[-1]] = replace(design, tops=())
            design = Design()
            if form == "design_load":
                design = replace(saved.get(words[-1], design), persistent=())
        elif form == "design_save":
            saved[words[-1]] = design
        elif form in ("read_sources", "read_verilog", "read_slang"):
            slang = form == "read_slang"
            # The options of this command, which later commands do not see.
            macros = {} if slang else {"YOSYS": "1"}
            _set_macros(words, macros)
            if "-formal" in words:
                macros.setdefault("FORMAL", "1")
            elif not {"-nosynthesis", "--no-synthesis-define"} & set(words):
                macros.setdefault("SYNTHESIS", "1")
            # Slang neither sees the defines of the Verilog frontend nor adds any.
            kept = {} if slang else dict(design.persistent)
            added = tuple(_read(words, files, macros, kept, slang))
            deferred = design.deferred
            if form == "read_sources":
                first = len(design.reads)
                deferred |= set(range(first, first + len(added)))
            design = replace(
                design,
                reads=design.reads + added,
                deferred=deferred,
                persistent=design.persistent if slang else tuple(kept.items()),
            )
            # Slang elaborates what this command reads before anything can delete.
            if slang:
                yield from ((added, top, ()) for top in tops)
        elif form == "delete":
            elaborated = frozenset(range(len(design.reads))) - design.deferred
            left_out = (*design.left_out, *_deleted(words, elaborated))
            design = replace(design, left_out=left_out)
        elif words[0] in ("hierarchy", "prep"):
            design = replace(
                design,
                deferred=frozenset(),
                tops=tuple(dict.fromkeys([*design.tops, *tops])),
            )
            # `prep` and `hierarchy -check` stop on a module that is unknown.
            if words[0] == "prep" or "-check" in words:
                yield from design.elaborations()
                design = replace(design, tops=())
    yield from design.elaborations()


def _after_parentheses(text: str, start: int) -> int:
    """Return the end of the next expression in parentheses."""
    depth = 0
    for match in re.compile(r"[()]").finditer(text, start):
        depth += 1 if match[0] == "(" else -1
        if depth == 0:
            return match.end()
    raise ValueError("unbalanced parentheses")


@cache
def _uses(text: str, modules: frozenset[str]) -> frozenset[str]:
    """Name the design modules that have an instance in a text."""
    return modules.intersection(INSTANCE.findall(text))


@cache
def _instances(text: str) -> dict[str, set[Instance]]:
    """List the instances in each module with the conditions around them."""
    found: dict[str, set[Instance]] = {}
    module = ""
    blocks: list[Guard] = []
    # For the last `if` at each depth, the conditions of its `else`.
    chains: dict[int, Guard] = {}
    guard: Guard = ()
    position = 0
    while match := WORD.search(text, position):
        # A condition guards only what follows it directly.
        if text[position : match.start()].strip():
            guard = ()
        start = position = match.end()
        word, name = match.groups()
        if word == "module":
            header = re.compile(r"\s+(?:automatic\s+)?(\w+)").match(text, start)
            assert header
            module, position = header[1], header.end()
            found[module] = set()
            blocks, chains, guard = [], {}, ()
        elif word == "if":
            position = _after_parentheses(text, start)
            condition = text[start:position]
            chains[len(blocks)] = (*guard, (True, condition))
            guard = (*guard, (False, condition))
        elif word == "else":
            guard = chains.get(len(blocks), ())
        else:
            if word == "begin":
                blocks.append(guard)
            elif word in ("end", "endcase"):
                blocks.pop()
            elif word:
                position = _after_parentheses(text, start)
                # Case labels are not followed, so the value is never known.
                blocks.append((*guard, (False, text[start:position] + " ?")))
            elif module:
                conditions = tuple(term for block in (*blocks, guard) for term in block)
                found[module].add((name, conditions))
            guard = ()
    return found


@cache
def _definitions(path: str) -> dict[str, list[tuple[Ifdefs, str]]]:
    """List each localparam of a file with its value and the tests around it."""
    code = ""
    starts: list[int] = []
    tests_at: list[Ifdefs] = []
    # Per open conditional, the tests of its branch and of the next branch.
    open_tests: list[tuple[Ifdefs, Ifdefs]] = []
    for text, keyword, name, _ in _pieces(path):
        starts.append(len(code))
        tests_at.append(tuple(test for branch, _ in open_tests for test in branch))
        code += text
        if keyword in ("ifdef", "ifndef"):
            wanted = keyword == "ifdef"
            open_tests.append((((name, wanted),), ((name, not wanted),)))
        elif keyword == "elsif":
            failed = open_tests[-1][1]
            open_tests[-1] = (*failed, (name, True)), (*failed, (name, False))
        elif keyword == "else":
            failed = open_tests[-1][1]
            open_tests[-1] = failed, failed
        elif keyword == "endif":
            open_tests.pop()
    found: dict[str, list[tuple[Ifdefs, str]]] = {}
    for match in CONSTANT.finditer(code):
        tests = tests_at[bisect_right(starts, match.start()) - 1]
        found.setdefault(match[1], []).append((tests, match[2]))
    return found


def _negate(values: Values) -> Values:
    """Apply `!` to every value."""
    return frozenset(None if value is None else int(not value) for value in values)


def _combine(symbol: str, left: Values, right: Values) -> Values:
    """Apply a binary operator to every pair of values."""

    def apply(a: int | None, b: int | None) -> int | None:
        # One side can settle `&&` and `||` even if the other is unknown.
        if symbol == "&&" and 0 in (a, b):
            return 0
        if symbol == "||" and (a or b):
            return 1
        if a is None or b is None:
            return None
        if symbol in COMPARISONS:
            return int(COMPARISONS[symbol](a, b))
        return int(symbol == "&&")

    return frozenset(apply(a, b) for a in left for b in right)


def _number(token: str) -> int:
    """Read a decimal, sized or unbased literal."""
    match = LITERAL.fullmatch(token)
    if match is None:
        raise ValueError(token)
    base = {"b": 2, "o": 8, "h": 16}.get((match[1] or "d").lower(), 10)
    return int(match[2], base)


def _evaluate(expression: str, value_of: Callable[[str], Values]) -> Values:
    """Return every value that a condition or a constant can have."""
    tokens = TOKEN.findall(expression)[::-1]
    levels = (("||",), ("&&",), ("==", "!="), ("<", "<=", ">", ">="))

    def operand() -> Values:
        token = tokens.pop()
        if token == "!":
            return _negate(operand())
        if token == "(":
            value = binary(0)
            if tokens.pop() != ")":
                raise ValueError(expression)
            return value
        if token[0].isdigit() or token[0] == "'":
            return frozenset({_number(token)})
        if token[0] in "`_" or token[0].isalpha():
            return value_of(token)
        raise ValueError(expression)

    def binary(level: int) -> Values:
        if level == len(levels):
            return operand()
        value = binary(level + 1)
        while tokens and tokens[-1] in levels[level]:
            symbol = tokens.pop()
            value = _combine(symbol, value, binary(level + 1))
        return value

    try:
        value = binary(0)
    except (IndexError, ValueError):
        return UNKNOWN
    return UNKNOWN if tokens else value


def _constant(
    package: str,
    constant: str,
    reads: tuple[Read, ...],
    packages: dict[str, str],
    seen: frozenset[tuple[str, str]] = frozenset(),
) -> Values:
    """Return every value that a constant of a design package can have.

    A macro that the read of the package does not define is an open switch. Both
    outcomes of a test of it are possible, and its value can be anything.
    """
    if (package, constant) in seen:
        return UNKNOWN
    seen |= {(package, constant)}
    scopes = [
        dict(read.packages[package]) for read in reads if package in read.packages
    ]
    values: set[int | None] = set()
    for macros in scopes or [{}]:

        def value_of(name: str) -> Values:
            if name.startswith("`"):
                if name[1:] not in macros:
                    return OPEN
                return _evaluate(macros[name[1:]], lambda _: UNKNOWN)
            other, _, inner = name.rpartition("::")
            if other and other not in packages:
                return UNKNOWN
            return _constant(other or package, inner, reads, packages, seen)

        for tests, expression in _definitions(packages[package]).get(constant, []):
            if all(defined or macro not in macros for macro, defined in tests):
                values |= _evaluate(expression, value_of)
    return frozenset(values) or UNKNOWN


def _can_be_on(guard: Guard, reads: tuple[Read, ...], packages: dict[str, str]) -> bool:
    """Tell whether a setting of the open switches can turn a block on.

    A block whose conditions also use a parameter counts only if the switches
    turn it on whatever the parameter is.
    """

    def value_of(name: str) -> Values:
        package, _, constant = name.rpartition("::")
        if package not in packages:
            return UNKNOWN
        return _constant(package, constant, reads, packages)

    values: Values = frozenset({1})
    for negated, condition in guard:
        term = _evaluate(condition, value_of)
        values = _combine("&&", values, _negate(term) if negated else term)
    if 1 in values:
        return True
    names = [name for _, condition in guard for name in NAME.findall(condition)]
    return None in values and all(
        name.rpartition("::")[0] in packages for name in names
    )


def _settle(guard: Guard) -> Guard | None:
    """Drop the conditions that name nothing, or return None for a block never built.

    Such a condition, like the 1'b1 of a block that only names its contents, is no
    condition at all.
    """
    left = []
    for negated, condition in guard:
        if NAME.search(condition):
            left.append((negated, condition))
            continue
        values = _evaluate(condition, lambda _: UNKNOWN)
        if (_negate(values) if negated else values) == {0}:
            return None
    return tuple(left)


def _left_out(
    holder: str, name: str, read: int, omissions: tuple[Omission, ...]
) -> bool:
    """Tell whether a design leaves out the instances of a module in one read."""
    return any(
        read in reads and fnmatchcase(holder, module) and fnmatchcase(name, kind)
        for module, kind, reads in omissions
    )


def _missing(
    reads: tuple[Read, ...],
    top: str,
    omissions: tuple[Omission, ...],
    modules: frozenset[str],
    packages: dict[str, str],
) -> Iterator[tuple[str, str]]:
    """Return each missing design module after the module that needs it."""
    absent = {name for read in reads for name in _uses(read.text, modules)}
    absent -= {name for read in reads for name in read.module_names}
    if not absent:
        return
    unguarded = []
    children: dict[str, list[tuple[str, Guard]]] = {}
    for index, read in enumerate(reads):
        for parent, instances in _instances(read.text).items():
            children[parent] = [
                (name, guard)
                for name, settings in instances
                if not _left_out(parent, name, index, omissions)
                and (guard := _settle(settings)) is not None
            ]
            for name, guard in children[parent]:
                if name not in absent:
                    continue
                if not guard:
                    unguarded.append((parent, name))
                elif _can_be_on(guard, reads, packages):
                    yield parent, name
    if not unguarded:
        return
    # The modules below the top with some setting of the open switches.
    reached: set[str] = set()
    pending = {top}
    while pending:
        parent = pending.pop()
        if parent in children:
            reached.add(parent)
            pending |= {
                name
                for name, guard in children[parent]
                if name not in reached
                and (not guard or _can_be_on(guard, reads, packages))
            }
    yield from (pair for pair in unguarded if pair[0] in reached)


def _missing_modules(root: Path) -> list[str]:
    """Report each module that a config below formal/ needs and does not read."""
    modules: dict[str, str] = {}
    packages: dict[str, str] = {}
    for path in sorted((root / "hw/rtl").rglob("*.*v")):
        if path.suffix in (".sv", ".v"):
            declared = _declarations(_text(str(path)))
            modules |= dict.fromkeys(declared[0], str(path))
            packages |= dict.fromkeys(declared[1], str(path))
    design_modules = frozenset(modules)
    missing = set()
    for sby in sorted((root / "formal").rglob("*.sby")):
        folder = sby.parent
        directory = folder.parent if folder.name in LOCAL_CONFIG_FOLDERS else folder
        source = sby_config.source(sby)
        # Many tasks differ only in commands that do not matter here.
        scripts = {}
        for config in map(source.task, source.tasks):
            script = tuple(filter(COMMANDS.match, config._script))
            scripts[script] = replace(config, _script=script, options={}, engines=[])
        for config in scripts.values():
            commands = config.parsed(directory)
            files = {
                name: os.path.normpath(directory / file)
                for name, file in config.files.items()
                if name.endswith(HDL_SUFFIXES)
            }
            for reads, top, omissions in _designs(commands, files):
                for parent, name in _missing(
                    reads, top, omissions, design_modules, packages
                ):
                    file = os.path.relpath(modules[name], root)
                    missing.add(
                        f"{sby.relative_to(root)}: {parent} has an instance of {name}. "
                        f"Read {file} before it and list it in [files]."
                    )
    return sorted(missing)


def _assert_sby_modules(root: Path) -> None:
    """Check every config below formal/ against the modules in hw/rtl."""
    missing = _missing_modules(root)
    assert not missing, "\n".join(missing)


def test_sby_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every formal config reads the design modules that it can need."""
    # Read each file and match each command once.
    monkeypatch.setattr(
        sby_config, "read_checked_text", cache(sby_config.read_checked_text)
    )
    monkeypatch.setattr(
        sby_config, "match_command_form", cache(sby_config.match_command_form)
    )
    _assert_sby_modules(Path(__file__).resolve().parents[1])


@pytest.mark.parametrize(
    "name, module, define, rejected",
    [
        ("vec_pmu.sby", "bf16_convert", "", True),
        ("fp_engine_twin.sby", "bf16_convert", "", True),
        ("fp_engine_twin.sby", "bf16_convert", "-D FROST_ZFBFMIN=0", False),
        ("fp_engine_twin.sby", "bf16_convert", "-D FROST_ZFBFMIN=1", True),
        # Its reads turn vector BF16 conversions on.
        ("bf16_walk_v256.sby", "bf16_convert", "", True),
        # The instance is in a header that the harness includes.
        ("zvkt_vtox.sby", "vec_vrf_read_arbiter", "", True),
    ],
)
def test_sby_modules_checks_a_proof_without_a_module(
    name: str, module: str, define: str, rejected: bool, tmp_path: Path
) -> None:
    """A proof needs the file of a module while its block can be on."""
    root = Path(__file__).resolve().parents[1]
    sby = sby_config.stage_proof(root / "formal" / name, root, tmp_path)
    _assert_sby_modules(tmp_path)

    text = sby.read_text()
    assert f" {module}.sv " in text
    text = text.replace(f" {module}.sv ", " ")
    if define:
        assert "-D SYNTHESIS " in text
        text = text.replace("-D SYNTHESIS ", f"-D SYNTHESIS {define} ")
    sby.write_text(text)
    if rejected:
        match = rf"{name}: \w+ has an instance of {module}\."
        with pytest.raises(AssertionError, match=match):
            _assert_sby_modules(tmp_path)
    else:
        _assert_sby_modules(tmp_path)


def _sample(
    root: Path, script: str, sources: dict[str, str], modules: Iterable[str]
) -> None:
    """Write a config below formal/investigations with its sources.

    Every module of `modules` and each source in hw/rtl has a file there.
    """
    rtl = root / "hw/rtl"
    rtl.mkdir(parents=True)
    for name in modules:
        (rtl / f"{name}.sv").write_text(f"module {name} ();\nendmodule\n")
    investigations = root / "formal/investigations"
    investigations.mkdir(parents=True)
    files = []
    for name, text in sources.items():
        if name.startswith("hw/rtl/"):
            (root / name).write_text(text)
            files.append(f"../{name}")
        else:
            (root / "formal" / name).write_text(text)
            files.append(name)
    files += [f"../hw/rtl/{name}.sv" for name in modules]
    (investigations / "sample.sby").write_text(
        "\n".join(["[script]", script, "[files]", *files, ""])
    )


def _assert_missing(root: Path, missing: Iterable[str]) -> None:
    """Check the modules that the sample config lacks."""
    assert _missing_modules(root) == sorted(
        f"formal/investigations/sample.sby: parent has an instance of {name}. "
        f"Read hw/rtl/{name}.sv before it and list it in [files]."
        for name in missing
    )


SWITCH = """
package switch_pkg;
`ifdef FROST_EXTRA
  localparam int ExtraSetting = `FROST_EXTRA;
`else
  localparam int ExtraSetting = 0;
`endif
  localparam bit Extra = ExtraSetting == 1;
endpackage
"""
PARENT = """
module parent #(
    parameter bit WIDE = 0
) ();
  leaf u_leaf ();
  // comment u_comment ();
  if (switch_pkg::Extra) begin : g_extra
    extra u_extra ();
  end
  if (WIDE) begin : g_wide
    wide #(.N(2)) u_wide ();
  end else begin : g_narrow
    narrow u_narrow ();
  end
endmodule
"""
SLANG = "read_slang --single-unit --top parent"
SOURCES = "switch.sv leaf.sv parent.sv"
ALL = f"read -sv {SOURCES}"
# After `read`, `delete` finds the instance only once `hierarchy` has run.
CUT = f"{ALL}\nhierarchy -top parent\ndelete t:extra"


@pytest.mark.parametrize(
    "script, missing",
    [
        (f"{SLANG} switch.sv leaf.sv extra.sv parent.sv", None),
        (f"{SLANG} {SOURCES}", "extra"),
        (f"{SLANG} switch.sv extra.sv parent.sv", "leaf"),
        (f"{SLANG} switch.sv leaf.sv stand_in.sv parent.sv", None),
        (f"{SLANG} -DSTAND_IN_OFF switch.sv leaf.sv stand_in.sv parent.sv", "extra"),
        (f"{SLANG} -DFROST_EXTRA=0 {SOURCES}", None),
        (f"{SLANG} -DFROST_EXTRA=1 {SOURCES}", "extra"),
        (f"{SLANG} -DFROST_EXTRA {SOURCES}", "extra"),
        # A blackboxed module needs its file, and so do the modules inside it.
        (f"{SLANG} --blackboxed-module leaf switch.sv extra.sv parent.sv", "leaf"),
        (f"{SLANG} --blackboxed-module parent {SOURCES}", "extra"),
        (f"{SLANG} --blackboxed-module leaf {SOURCES} extra.sv", None),
        ("read -sv switch.sv leaf.sv\nread -sv parent.sv\nprep -top parent", "extra"),
        (f"read -sv extra.sv\ndesign -reset\n{ALL}\nprep -top parent", "extra"),
        # The read that holds the package sets the switch, not another one.
        (
            "read -sv -D FROST_EXTRA=0 switch.sv leaf.sv\nread -sv parent.sv\n"
            "prep -top parent",
            None,
        ),
        (
            "read -sv switch.sv leaf.sv\nread -sv -D FROST_EXTRA=0 parent.sv\n"
            "prep -top parent",
            "extra",
        ),
        (
            "read -sv -D FROST_EXTRA=0 leaf.sv\nread -sv switch.sv parent.sv\n"
            "prep -top parent",
            "extra",
        ),
        (f"verilog_defines -DFROST_EXTRA=0\n{ALL}\nprep -top parent", None),
        (f"read -define FROST_EXTRA\n{ALL}\nprep -top parent", "extra"),
        # The Verilog frontend keeps the defines of its files until the design ends.
        # Slang starts each command without them.
        (f"read -sv off.sv\n{ALL}\nprep -top parent", None),
        (f"read -sv off.sv\ndesign -reset\n{ALL}\nprep -top parent", "extra"),
        (f"read -sv off.sv\n{SLANG} {SOURCES}", "extra"),
        (f"{SLANG} off.sv {SOURCES}", None),
        (f"{SLANG} off.sv {SOURCES}\n{SLANG} {SOURCES}", "extra"),
        # `delete` sees only elaborated modules.
        (f"{ALL}\ndelete t:extra\nprep -top parent", "extra"),
        (f"{CUT}\nprep -top parent", None),
        (f"read_verilog -sv {SOURCES}\ndelete t:extra\nprep -top parent", None),
        (f"{SLANG} {SOURCES}\ndelete t:extra\nprep -top parent", "extra"),
        # A deletion covers the reads before it and ends with the check.
        (f"{ALL}\nhierarchy -check -top parent\ndelete t:extra", "extra"),
        (f"{ALL}\nprep -top parent\ndelete t:extra", "extra"),
        (
            "read_verilog -sv switch.sv leaf.sv\ndelete t:extra\n"
            "read_verilog -sv parent.sv\nprep -top parent",
            "extra",
        ),
        (f"{ALL}\nhierarchy -top parent\ndelete parent/t:extra", None),
        (f"{ALL}\nhierarchy -top parent\ndelete leaf/t:extra", "extra"),
        (f"{ALL}\nhierarchy -top parent\ndelete t:* t:extra %d", "extra"),
        # Each design has its own reads and omissions.
        (
            f"{SLANG} --blackboxed-module extra {SOURCES}\n"
            f"design -reset\n{SLANG} {SOURCES}",
            "extra",
        ),
        (
            f"{SLANG} {SOURCES}\ndesign -reset\n"
            f"{SLANG} --blackboxed-module extra {SOURCES}",
            "extra",
        ),
        (f"{CUT}\nprep -top parent\ndesign -reset\n{ALL}\nprep -top parent", "extra"),
        (f"{ALL}\nprep -top parent\ndesign -reset\n{CUT}\nprep -top parent", "extra"),
        (f"{CUT}\ndesign -stash kept\n{ALL}\nprep -top parent", "extra"),
        (f"{CUT}\ndesign -stash kept\ndesign -load kept\nprep -top parent", None),
        (
            f"{ALL}\nhierarchy -top parent\ndesign -save kept\ndelete t:extra\n"
            "design -load kept\nprep -top parent",
            "extra",
        ),
    ],
)
def test_sby_modules_follows_the_reads_of_a_script(
    script: str, missing: str | None, tmp_path: Path
) -> None:
    """A stand-in, an omission in its design or a fixed switch replaces a file."""
    stand_in = "`ifndef STAND_IN_OFF\nmodule extra ();\nendmodule\n`endif\n"
    _sample(
        tmp_path,
        script,
        {
            "stand_in.sv": stand_in,
            "off.sv": "`define FROST_EXTRA 0\n",
            "hw/rtl/switch.sv": SWITCH,
            "hw/rtl/parent.sv": PARENT,
        },
        ("leaf", "extra", "wide", "narrow", "comment"),
    )
    _assert_missing(tmp_path, [missing] if missing else [])


PAIR = """
package pair_pkg;
`ifdef FROST_LEFT
  localparam int LeftSetting = `FROST_LEFT;
`else
  localparam int LeftSetting = 0;
`endif
  localparam bit Left = LeftSetting == 1;
`ifdef FROST_RIGHT
  localparam int RightSetting = `FROST_RIGHT;
`else
  localparam int RightSetting = 0;
`endif
  localparam bit Right = RightSetting == 1;
  localparam bit Both = Left && Right;
  localparam bit Always = 1'b1;
endpackage
"""
CHAIN = """
module parent #(
    parameter bit WIDE = 0
) ();
  if (CONDITION) begin : g_then
    extra u_extra ();
  end else if (pair_pkg::Right) begin : g_elif
    other u_other ();
  end else begin : g_else
    third u_third ();
  end
endmodule
"""


@pytest.mark.parametrize(
    "condition, defines, missing",
    [
        ("pair_pkg::Left", "", "extra other third"),
        ("pair_pkg::Left", "-DFROST_LEFT=1", "extra"),
        ("pair_pkg::Left", "-DFROST_LEFT=0", "other third"),
        ("pair_pkg::Left", "-DFROST_LEFT=1 -DFROST_RIGHT=1", "extra"),
        ("pair_pkg::Left", "-DFROST_LEFT=0 -DFROST_RIGHT=1", "other"),
        ("pair_pkg::Left", "-DFROST_LEFT=0 -DFROST_RIGHT=0", "third"),
        ("!pair_pkg::Left", "-DFROST_LEFT=1 -DFROST_RIGHT=0", "third"),
        ("!pair_pkg::Left", "-DFROST_LEFT=0", "extra"),
        ("pair_pkg::LeftSetting == 0", "-DFROST_LEFT=0", "extra"),
        ("pair_pkg::LeftSetting != 0", "-DFROST_LEFT=1", "extra"),
        ("pair_pkg::Left == 1'b0", "-DFROST_LEFT=1 -DFROST_RIGHT=0", "third"),
        (
            "pair_pkg::Left && pair_pkg::Right",
            "-DFROST_LEFT=0 -DFROST_RIGHT=1",
            "other",
        ),
        (
            "pair_pkg::Left && pair_pkg::Right",
            "-DFROST_LEFT=1 -DFROST_RIGHT=1",
            "extra",
        ),
        ("pair_pkg::Left && pair_pkg::Right", "-DFROST_LEFT=1", "extra other third"),
        ("pair_pkg::Both", "-DFROST_LEFT=1 -DFROST_RIGHT=0", "third"),
        ("pair_pkg::Left || pair_pkg::Right", "-DFROST_LEFT=1", "extra"),
        (
            "!(pair_pkg::Left || pair_pkg::Right)",
            "-DFROST_LEFT=0 -DFROST_RIGHT=1",
            "other",
        ),
        ("pair_pkg::Always", "", "extra"),
        ("!pair_pkg::Always", "-DFROST_RIGHT=1", "other"),
        ("1'b1", "", "extra"),
        ("1'b0", "", "other third"),
        # A parameter decides what the switches leave to it.
        ("pair_pkg::Left && WIDE", "-DFROST_LEFT=1 -DFROST_RIGHT=1", ""),
        ("pair_pkg::Left && WIDE", "-DFROST_LEFT=0 -DFROST_RIGHT=1", "other"),
        ("pair_pkg::Left || WIDE", "-DFROST_LEFT=1", "extra"),
        ("pair_pkg::Left || WIDE", "-DFROST_LEFT=0", ""),
        ("pair_pkg::Left || WIDE", "", "extra"),
        ("pair_pkg::LeftSetting > 0", "-DFROST_LEFT=0", "other third"),
        ("pair_pkg::LeftSetting >= 1", "-DFROST_LEFT=1", "extra"),
        # A switch can turn a block on whatever the parameter is.
        ("WIDE > 0 || pair_pkg::Left", "-DFROST_LEFT=1", "extra"),
        ("WIDE > 0 || pair_pkg::Left", "-DFROST_LEFT=0", ""),
        # An expression that the test cannot evaluate counts as possibly true.
        ("pair_pkg::Left ? 1'b0 : 1'b1", "-DFROST_LEFT=1", "extra other third"),
    ],
)
def test_sby_modules_follows_the_switches_that_a_condition_names(
    condition: str, defines: str, missing: str, tmp_path: Path
) -> None:
    """A module is exempt only while its block is sure to be off."""
    _sample(
        tmp_path,
        f"{SLANG} {defines} switch.sv parent.sv",
        {
            "hw/rtl/switch.sv": PAIR,
            "hw/rtl/parent.sv": CHAIN.replace("CONDITION", condition),
        },
        ("extra", "other", "third"),
    )
    _assert_missing(tmp_path, missing.split())


NESTED = """
module parent ();
  if (switch_pkg::Extra) begin : g_extra
    wrapper u_wrapper ();
  end
endmodule
module wrapper ();
  extra u_extra ();
endmodule
"""


@pytest.mark.parametrize(
    "defines, missing",
    [("", ["extra"]), ("-DFROST_EXTRA=1", ["extra"]), ("-DFROST_EXTRA=0", [])],
)
def test_sby_modules_looks_below_a_block_that_can_be_on(
    defines: str, missing: list[str], tmp_path: Path
) -> None:
    """A module that only a switch puts below the top needs its modules too."""
    _sample(
        tmp_path,
        f"{SLANG} {defines} switch.sv parent.sv",
        {"hw/rtl/switch.sv": SWITCH, "hw/rtl/parent.sv": NESTED},
        ("extra",),
    )
    assert _missing_modules(tmp_path) == [
        f"formal/investigations/sample.sby: wrapper has an instance of {name}. "
        f"Read hw/rtl/{name}.sv before it and list it in [files]."
        for name in missing
    ]


LOOP = """
module parent ();
  for (genvar i = 0; i < 2; i++) begin : gen_copy
    `include "body.svh"
  end
endmodule
"""
SWITCHED = LOOP.replace("    `include", "    if (switch_pkg::Extra) `include")


@pytest.mark.parametrize(
    "parent, body, defines, missing",
    [
        (LOOP, "  extra u_extra ();\n", "", "extra"),
        (LOOP, "  extra u_extra ();\n", "extra.sv", None),
        (LOOP, '`include "inner.svh"\n', "", "extra"),
        (LOOP, "`ifdef USE\n  extra u_extra ();\n`endif\n", "", None),
        (LOOP, "`ifdef USE\n  extra u_extra ();\n`endif\n", "-DUSE", "extra"),
        (LOOP, "  // extra u_extra ();\n", "", None),
        (SWITCHED, "extra u_extra ();\n", "", "extra"),
        (SWITCHED, "extra u_extra ();\n", "-DFROST_EXTRA=0", None),
        (
            LOOP,
            '`ifndef BODY\n`define BODY\n`include "body.svh"\n'
            "  extra u_extra ();\n`endif\n",
            "",
            "extra",
        ),
        (
            '`include "macros.svh"\n' + LOOP,
            "`ifdef FROM_HEADER\n  extra u_extra ();\n`endif\n",
            "",
            "extra",
        ),
    ],
)
def test_sby_modules_reads_the_headers_of_a_file(
    parent: str, body: str, defines: str, missing: str | None, tmp_path: Path
) -> None:
    """A header's instances belong to the module and the block around them."""
    _sample(
        tmp_path,
        f"{SLANG} {defines} switch.sv parent.sv",
        {
            "body.svh": body,
            "inner.svh": "  extra u_extra ();\n",
            "macros.svh": "`define FROM_HEADER\n",
            "hw/rtl/switch.sv": SWITCH,
            "hw/rtl/parent.sv": parent,
        },
        ("extra",),
    )
    _assert_missing(tmp_path, [missing] if missing else [])


def test_sby_modules_reads_every_spelling_of_a_macro_option() -> None:
    """A bare definition is 1, and -U removes a macro."""
    macros = {"OLD": "1"}
    _set_macros(["-D", "A", "-DB=0", "-D", "C=2", "-U", "OLD", "-UB"], macros)
    assert macros == {"A": "1", "C": "2"}
