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

"""Check the quoted Verilog includes staged for every SymbiYosys config."""

import re
from collections.abc import Iterable, Iterator
from functools import cache
from pathlib import Path

import pytest

import sby_config
import store_completion_cofactor

HDL_SUFFIXES = (".sv", ".svh", ".v", ".vh")
LOCAL_CONFIG_FOLDERS = {"investigations", "standalone"}
DIRECTIVE = re.compile(
    r'/\*.*?\*/|//[^\n]*|"(?:\\.|[^"\\])*"'
    r'|`(?:(include)\b(?:\s|/\*.*?\*/|//[^\n]*\n)*"([^"\n]+)"'
    r"|(ifdef|ifndef|elsif|define|undef)\s+([A-Za-z_][A-Za-z0-9_$]*)"
    r"|(else|endif)\b)",
    re.DOTALL,
)
Directive = tuple[int, str, str]


def _directives(text: str) -> tuple[Directive, ...]:
    """Extract preprocessor directives outside comments and strings."""
    directives = []
    for match in DIRECTIVE.finditer(text):
        include, header, macro_directive, macro, branch = match.groups()
        if keyword := include or macro_directive or branch:
            line = text.count("\n", 0, match.start()) + 1
            directives.append((line, keyword, header or macro or ""))
    return tuple(directives)


def _missing_includes(
    name: str,
    staged: dict[str, tuple[Directive, ...]],
    defines: set[str],
    ancestors: frozenset[tuple[str, frozenset[str]]] = frozenset(),
) -> Iterator[tuple[str, int, str]]:
    """Follow active includes and apply local defines to the current read."""
    state = (name, frozenset(defines))
    if state in ancestors:
        return
    ancestors = ancestors | {state}
    active = True
    branches: list[tuple[bool, bool]] = []
    for line, keyword, argument in staged[name]:
        if keyword in ("ifdef", "ifndef"):
            taken = (argument in defines) == (keyword == "ifdef")
            branches.append((active, taken))
            active = active and taken
        elif keyword in ("elsif", "else"):
            parent, taken = branches[-1]
            matches = keyword == "else" or argument in defines
            active = parent and not taken and matches
            branches[-1] = parent, taken or matches
        elif keyword == "endif":
            active, _ = branches.pop()
        elif active:
            if keyword == "define":
                defines.add(argument)
            elif keyword == "undef":
                defines.discard(argument)
            elif argument in staged:
                yield from _missing_includes(argument, staged, defines, ancestors)
            else:
                yield name, line, argument


def _command_defines(args: tuple[str, ...]) -> set[str]:
    """Read both Yosys spellings of a command-line macro definition."""
    defines = set()
    words = iter(args)
    for word in words:
        if word == "-D":
            word = "-D" + next(words)
        if word.startswith("-D"):
            defines.add(word[2:].partition("=")[0])
    return defines


def _task_missing_includes(
    commands: Iterable[sby_config.ParsedCommand],
    staged: dict[str, tuple[Directive, ...]],
) -> Iterator[tuple[str, int, str]]:
    """Check each read under the macro scope of its frontend."""
    persistent: set[str] = set()
    for command in commands:
        form = command.form.id
        args = command.args[1:]
        if form == "read_define":
            persistent.update(args[1:])
        elif form == "verilog_defines":
            persistent.update(_command_defines(args))
        elif form in ("design_reset", "design_stash", "design_load"):
            persistent.clear()
        elif form in ("read_sources", "read_verilog", "read_slang"):
            defines = _command_defines(args)
            slang = form == "read_slang"
            if slang:
                if "--no-synthesis-define" not in args:
                    defines.add("SYNTHESIS")
            else:
                defines.update(persistent)
                defines.add("YOSYS")
                if "-formal" in args:
                    defines.add("FORMAL")
                elif "-nosynthesis" not in args:
                    defines.add("SYNTHESIS")
            for name in args:
                if name in staged:
                    # Slang's --single-unit shares macros across the read.
                    scope = defines if slang else defines.copy()
                    yield from _missing_includes(name, staged, scope)


def _assert_sby_includes(formal: Path) -> None:
    """Check the staged basenames using the repository's shared [files] lists."""

    @cache
    def read_directives(path: Path) -> tuple[Directive, ...]:
        """Read and tokenize each shared HDL source once during the audit."""
        return _directives(sby_config.read_checked_text(path))

    missing = set()
    for sby in sorted(formal.rglob("*.sby")):
        # Investigations and standalone targets are invoked from formal/.
        directory = formal if sby.parent.name in LOCAL_CONFIG_FOLDERS else sby.parent
        source = sby_config.source(sby)
        files = source.task(next(iter(source.tasks))).files
        staged = {
            dest: read_directives((directory / path).resolve())
            for dest, path in files.items()
            if dest.endswith(HDL_SUFFIXES)
        }
        if sby_config.store_completion_cone_helper(sby):
            wrapper = directory / files["tomasulo_wrapper.sv"]
            staged["store_completion_cofactor_cone.svh"] = _directives(
                store_completion_cofactor.project(sby_config.read_checked_text(wrapper))
            )
        # A config with all literal targets staged is closed under inclusion.
        if all(
            keyword != "include" or argument in staged
            for directives in staged.values()
            for _, keyword, argument in directives
        ):
            continue
        for task in source.tasks:
            commands = source.task(task).parsed(directory)
            for name, line, header in _task_missing_includes(commands, staged):
                missing.add(
                    f"{sby.relative_to(formal)}:{task}: {name}:{line}: "
                    f"{header!r} is missing from [files]"
                )
    assert not missing, "\n".join(sorted(missing))


def test_sby_include_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every formal config stages the transitive includes used by its tasks."""
    # Reuse validated HDL bytes across tasks during the checkout audit.
    monkeypatch.setattr(
        sby_config, "read_checked_text", cache(sby_config.read_checked_text)
    )
    _assert_sby_includes(Path(__file__).resolve().parents[1] / "formal")


@pytest.mark.parametrize("after_read", ["", "checked: setundef -undriven -zero\n"])
def test_sby_include_files_rejects_missing_nested_header(
    tmp_path: Path, after_read: str
) -> None:
    """A nested include needs a [files] entry even if it exists on disk."""
    investigations = tmp_path / "investigations"
    investigations.mkdir()
    sby = investigations / "sample.sby"
    config = (
        "[tasks]\nplain\nchecked\n"
        "[script]\n"
        "plain: read -sv top.sv\n"
        "checked: verilog_defines -DENABLE_HEADER\n"
        "checked: read -formal -sv top.sv\n"
        f"{after_read}"
        "[files]\ntop.sv\nmiddle.svh\n"
    )
    (tmp_path / "top.sv").write_text(
        '/* `include "block_comment.svh" */\n'
        '// `include "line_comment.svh"\n'
        "`ifdef ENABLE_HEADER\n"
        "`ifdef FORMAL\n"
        '`include "middle.svh"\n'
        "`else\n"
        '`include "simulation_only.svh"\n'
        "`endif\n"
        "`endif\n"
        "module top; endmodule\n"
    )
    (tmp_path / "middle.svh").write_text(
        '`define NESTED\n`ifdef NESTED\n`include "leaf.svh"\n`endif\n'
    )
    (tmp_path / "leaf.svh").touch()

    sby.write_text(config + "leaf.svh\n")
    _assert_sby_includes(tmp_path)

    sby.write_text(config)
    with pytest.raises(
        AssertionError, match=r"sample\.sby:checked: middle\.svh:3: 'leaf\.svh'"
    ):
        _assert_sby_includes(tmp_path)
