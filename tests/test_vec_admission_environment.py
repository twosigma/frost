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

"""Pin the input environments of the vector admission proofs.

``vec_issue_admission`` and the decode tasks of ``vec_head_admission`` assume only
reset, so instruction words, vtype, ``vl``, ``vstart`` and operands are free. The
overlap tasks of ``vec_head_admission`` are deliberately narrow: one head running
``vle32.v`` or ``vse32.v`` with one ``vl``, vtype and base value per translation
mode, one walk reply and no late flush. Their constants are assumptions in the
head's proof blocks, so a change to any environment must come with a change to the
description in ``formal/README.md``.

This test reads the assumptions that each task's defines leave in the production
sources and compares the complete list with the one recorded here. Each assumption
is recorded with the process it sits in and every ``if`` condition around it, so
moving an assumption under a new condition, or out of the condition it has, changes
the list. A reader that does not model the construct around an assumption (``else``,
``case``, a loop, a function) fails instead of guessing. Conditional directives are
evaluated against the task's ``-D`` defines and the macros that ``read -formal``
defines itself. The read does not expand the preprocessor and does not tokenize like
the tools, so it fails on any text that could change what they compile behind its
back: a conditional directive that shares its line with other text or does not take
exactly its one name; any ``define``, ``undef``, ``include`` or macro use in the active
text of the file it reads; a macro that the file tests and a file read before it
defines or undefines; an escaped identifier, a control character other than tab or
newline, or a comment that opens with a tool name; and a read command or script line
that it does not follow. The values that ``formal/README.md`` quotes for the overlap
head are taken from the recorded list and must appear in its row.
"""

from collections import Counter
from pathlib import Path
import re

import pytest

ROOT = Path(__file__).resolve().parent.parent
VECTOR = ROOT / "hw/rtl/cpu_and_mem/cpu/vector"
FORMAL = ROOT / "formal"
# The macros that the built-in frontend defines itself when a task reads `read -formal`.
# `read_slang` defines SYNTHESIS, which the issue task also passes with -D.
FRONTEND_DEFINES = {"FORMAL", "YOSYS"}

# A conditional directive alone on its line, once strings and comments are blanked:
# ifdef, ifndef and elsif take exactly one name, else and endif take none.
DIRECTIVE_LINE = re.compile(
    r"[ \t]*`(?:(?P<kind>ifdef|ifndef|elsif)[ \t]+(?P<name>[A-Za-z_][A-Za-z0-9_$]*)"
    r"|(?P<bare>else|endif))[ \t]*"
)
# A conditional directive anywhere on a line, even one written with a gap.
CONDITIONAL_WORD = re.compile(r"`[ \t]*(?:ifdef|ifndef|elsif|else|endif)\b")
STRING = re.compile(r'"(?:\\.|[^"\\\n])*"')
# Tools do not agree on a control character: some end a `//` comment at one.
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
# Yosys and slang skip the text between `translate_off` and `translate_on` when a
# comment holds them, as in `// synopsys translate_off`.
TRANSLATE_COMMENT = re.compile(r"translate_(?:off|on)", re.I)
# Strings come first so that comment markers inside them stay text.
STRING_OR_COMMENT = re.compile(r'"(?:\\.|[^"\\\n])*"|/\*.*?\*/|//[^\n]*', re.DOTALL)
TOKEN = re.compile(
    r'"(?:\\.|[^"\\\n])*"'  # a string stays whole
    r"|[A-Za-z_][A-Za-z0-9_$]*"  # a name or keyword
    r"|[0-9][0-9A-Za-z_']*"  # a number, or the width of a sized literal
    r"|\S"
)

# A process is part of what an assume means: a clocked sample and a continuous
# constraint are different environments.
PROCESSES = {"always", "always_comb", "always_ff", "always_latch", "initial", "final"}
CLOCKED = {"always", "always_ff"}
# Constructs this reader does not follow. An assume under one of them has a
# condition it cannot record, so the read fails.
UNTRACKED = {"else", "do", "forever"}
UNTRACKED_WITH_CONDITION = {"for", "foreach", "while", "repeat", "wait"}
# Statements that constrain the environment. Yosys reads ``restrict`` as an assume.
CONSTRAINTS = {"assume", "restrict"}
# Opening keyword -> the keywords that may close it.
OPENERS = {
    "begin": {"end"},
    "case": {"endcase"},
    "casez": {"endcase"},
    "casex": {"endcase"},
    "randcase": {"endcase"},
    "fork": {"join", "join_any", "join_none"},
    "function": {"endfunction"},
    "task": {"endtask"},
}
CLOSERS = {closer for closers in OPENERS.values() for closer in closers}

DECODE_ASSUMES = ["always_ff @(posedge i_clk) assume (i_rst == !f_decode_past);"]
ISSUE_ASSUMES = ["always_ff @(posedge i_clk) assume (i_rst == !f_issue_past);"]
# The overlap environment, statement by statement. The head is at tag 3 and runs
# one of two instruction words with vl 4, e32/m1, vstart 0 and one base register
# value per translation mode. Older-store and backend completion, the timing of
# walk replies, the fault and cache-attribute choice of a reply and a full flush
# before the CDB completion stay free; a reply carries one PPN, level and
# permission set, the memory unit and the uncached port never respond, and the
# VRF read grant and prepare enable are always on.
OVERLAP_ASSUMES = [
    "always_comb assume (i_vrf_read_grant);",
    "always_comb assume (i_prepare_enable && i_vrf_read_grant);",
    "always_comb assume (i_head_tag == 3 && !i_rob_empty && i_head_safe);",
    "always_comb assume (i_head_is_vmem == f_head_live && i_head_insn == "
    "(f_decode_store ? 32'h02056427 : 32'h02056407));",
    "always_comb assume (i_head_vmt_idx == 1 && i_vl == 4 && i_vtype == 9'h10 && "
    "i_vstart == 0);",
    "always_comb assume (i_rf_read_data == (f_translated ? 64'h400100 : "
    "64'h80000100));",
    "always_comb assume (i_translate == f_translated && !i_eff_priv_u && !i_sum && "
    "!i_mxr && i_pm_mode == riscv_pkg::EnvcfgPmmOff);",
    "always_comb assume (i_vec_idle == f_older_done_q);",
    "always_comb assume (i_older_vec_store_busy == (f_older_store && "
    "!f_older_done_q));",
    "always_comb assume (i_sq_committed_empty == f_scalar_done_q);",
    "always_comb assume (!i_vmu_done && !i_vmu_fatal && !i_fatal_stop);",
    "always_comb assume (!i_unc_port_ready && !i_unc_resp_valid && !i_unc_resp_error);",
    "always_comb assume (i_walk_resp_valid == (f_pending_q && f_reply && "
    "!i_tlb_invalidate));",
    "always_comb assume (i_walk_resp.vpn == f_vpn_q && i_walk_resp.ppn == 44'h80000 "
    "&& i_walk_resp.level == 0 && i_walk_resp.perm_r && i_walk_resp.perm_w && "
    "i_walk_resp.perm_d && !i_walk_resp.perm_u && i_walk_resp.pbmt == "
    "(f_uncached ? riscv_pkg::PbmtNc : riscv_pkg::PbmtPma) && "
    "i_walk_resp.fault_kind == (f_fault ? riscv_pkg::DFAULT_PAGE : "
    "riscv_pkg::DFAULT_NONE));",
    "always_comb assume (i_commit_valid == (f_cdb_d1_q && !f_retired_q && !f_fault "
    "&& !f_uncached));",
    "always_comb assume (i_commit_tag == 3 && !i_commit_exception);",
    "always_comb if (f_cdb_q) assume (!i_flush_all);",
    "always_ff @(posedge i_clk) assume (i_rst == !f_past_valid);",
]

# What formal/README.md says about the overlap head beyond the quoted values.
README_HEAD_CLAIMS = (
    "The decode tasks assume only reset",
    "read, write and dirty non-user permissions",
    "a full flush is free only until the CDB completion",
    "The VRF read grant and prepare enable are always on",
    "never reports completion or a fatal error",
    "never ready and never responds",
    "test_vec_admission_environment",
    "It does not expand the preprocessor or tokenize like the tools",
    "lacks its one name",
    "the `FORMAL` and `YOSYS` macros that `read -formal` defines",
    "any `define`, `undef`, `include` or macro use in the active text of the file it reads",
    "a macro that the file tests and a file read before it defines or undefines",
    "an escaped identifier, a control character other than tab or newline, or a comment "
    "with `translate_off` or `translate_on`",
    "A script line that sets defines outside a read, or a read command with an option "
    "other than `-formal`, `-sv`, `-D`, `-G`, `--top`, `--single-unit` or "
    "`--blackboxed-module`, fails too",
)
ABI_NAMES = (
    "zero ra sp gp tp t0 t1 t2 s0 s1 a0 a1 a2 a3 a4 a5 a6 a7 "
    "s2 s3 s4 s5 s6 s7 s8 s9 s10 s11 t3 t4 t5 t6"
).split()


def blank(text: str) -> str:
    """Replace every character except newlines with a space."""
    return re.sub(r"[^\n]", " ", text)


def read_exact(path: Path) -> str:
    """Return the text of ``path`` with its line ends as stored, so no CR is lost."""
    with path.open(encoding="utf-8", newline="") as handle:
        return handle.read()


def lexical_text(path: Path) -> str:
    """Return ``path`` with comments blanked and strings kept, if the tools read it alike.

    Text that the tools may split into tokens differently from this read raises,
    active or not: a control character (some tools end a ``//`` comment at one), an
    escaped identifier (which can hold ``//`` or ``/*``, so the code after it would
    look like a comment) and a comment that skips text, as ``translate_off`` does.
    """
    raw = read_exact(path)

    def line_of(position: int) -> int:
        return raw.count("\n", 0, position) + 1

    control = CONTROL.search(raw)
    if control:
        raise AssertionError(
            f"{path.name}:{line_of(control.start())}: a control character other than "
            "tab or newline, which tools do not agree on as a line end"
        )

    def keep_strings(found: re.Match[str]) -> str:
        if found.group()[0] == '"':
            return found.group()
        assert TRANSLATE_COMMENT.search(found.group()) is None, (
            f"{path.name}:{line_of(found.start())}: a comment with translate_off or "
            "translate_on, which the tools read as an instruction to skip text"
        )
        return blank(found.group())

    text = STRING_OR_COMMENT.sub(keep_strings, raw)
    for number, line in enumerate(text.split("\n"), 1):
        code = STRING.sub(lambda found: blank(found.group()), line)
        assert "\\" not in code, (
            f"{path.name}:{number}: a backslash outside a string or comment; an "
            "escaped identifier can hold `//` or `/*`, which this read would take "
            "for a comment"
        )
    return text


def active_source(path: Path, defines: set[str]) -> str:
    """Return ``path`` with comments and every line the defines exclude blanked.

    Blanked text keeps its length and its newlines, so a position in the result is
    the position in the file. Only conditional directives are evaluated, and only
    when each stands alone on its line: a line holding one together with other text
    raises, whether the lines around it are active or not, because the lines are
    blanked whole and the text beside a directive would be dropped or kept with it.
    """
    text = lexical_text(path)
    lines = []
    stack: list[tuple[bool, bool]] = []  # (parent active, a branch was taken)
    active = True
    for number, line in enumerate(text.split("\n"), 1):
        code = STRING.sub(lambda found: blank(found.group()), line)
        match = DIRECTIVE_LINE.fullmatch(code)
        if match is None:
            assert CONDITIONAL_WORD.search(code) is None, (
                f"{path.name}:{number}: a conditional directive shares its line with "
                "other text or does not take exactly its one name; put each of "
                "`ifdef, `ifndef, `elsif, `else and `endif alone on its line, so this "
                "read never has to guess which text it governs"
            )
            lines.append(line if active else blank(line))
            continue
        kind, name = match["kind"] or match["bare"], match["name"]
        if kind in ("ifdef", "ifndef"):
            taken = (name in defines) == (kind == "ifdef")
            stack.append((active, taken))
            active = active and taken
        else:
            assert stack, f"{path}: `{kind} without an open conditional"
            if kind == "elsif":
                parent, taken = stack[-1]
                take = not taken and name in defines
                stack[-1] = (parent, taken or take)
                active = parent and take
            elif kind == "else":
                parent, taken = stack[-1]
                stack[-1] = (parent, True)
                active = parent and not taken
            else:
                active, _ = stack.pop()
        lines.append(blank(line))
    assert not stack, f"{path}: unbalanced conditionals"
    return "\n".join(lines)


def scan_assumptions(text: str, origin: str) -> list[str]:
    """Return each assume of ``text`` after the process and conditions it sits under.

    ``text`` has its comments blanked and its inactive lines removed. The scan
    follows ``begin``/``end`` blocks and single statements, so every enclosing
    ``if (...)`` is kept in order. Parenthesized groups are skipped whole, since no
    statement lives inside one.
    """
    tokens = [
        (found.group(), found.start(), found.end()) for found in TOKEN.finditer(text)
    ]
    count = len(tokens)

    def where(index: int) -> str:
        line = text.count("\n", 0, tokens[index][1]) + 1
        return f"{origin}:{line}"

    for index, (word, _, _) in enumerate(tokens):
        if word == "`":
            used = tokens[index + 1][0] if index + 1 < count else ""
            raise AssertionError(
                f"{where(index)}: the active text uses `{used}`, which this read does "
                "not expand; no `define, `undef, `include or macro use may be active "
                "in a file whose assumptions it reads"
            )

    def group_end(index: int) -> int:
        """Return the index after the parenthesized group that opens at ``index``."""
        depth = 0
        for end in range(index, count):
            depth += {"(": 1, ")": -1}.get(tokens[end][0], 0)
            if tokens[end][0] in CONSTRAINTS:
                raise AssertionError(
                    f"{where(end)}: `{tokens[end][0]}` inside parentheses, such as a "
                    "macro argument, is not read; write it as a statement"
                )
            if depth == 0:
                return end + 1
        raise AssertionError(f"{where(index)}: unbalanced parentheses")

    def span(first: int, after: int) -> str:
        """Return the source of tokens ``first`` to ``after - 1``, spacing collapsed."""
        return " ".join(text[tokens[first][1] : tokens[after - 1][2]].split())

    found: list[str] = []
    frames: list[tuple[set[str], tuple[tuple[str, bool], ...]]] = []
    pending: list[tuple[str, bool]] = []  # prefixes of the statement being read
    index = 0
    while index < count:
        word = tokens[index][0]
        follows = tokens[index + 1][0] if index + 1 < count else ""
        previous = tokens[index - 1][0] if index else ""
        if word == "(":
            index = group_end(index)
        elif word == ";":
            pending.clear()
            index += 1
        elif word == "if" and follows == "(":
            after = group_end(index + 1)
            pending.append((span(index, after), True))
            index = after
        elif word in PROCESSES:
            after = index + 1
            if word in CLOCKED and follows == "@":
                after = (
                    group_end(index + 2) if tokens[index + 2][0] == "(" else index + 3
                )
            pending.append((span(index, after), True))
            index = after
        elif word in UNTRACKED:
            pending.append((word, False))
            index += 1
        elif word in UNTRACKED_WITH_CONDITION and follows == "(":
            pending.append((word, False))
            index = group_end(index + 1)
        elif word in OPENERS and not (
            word == "fork" and previous in ("wait", "disable")
        ):
            if word == "begin":
                frames.append((OPENERS[word], tuple(pending)))
                index += 3 if follows == ":" else 1  # a block name follows the colon
            else:
                frames.append((OPENERS[word], (*pending, (word, False))))
                index = group_end(index + 1) if word.startswith("case") else index + 1
            pending.clear()
        elif word in CLOSERS:
            assert frames, f"{where(index)}: `{word}` closes nothing"
            closers, _ = frames.pop()
            assert word in closers, (
                f"{where(index)}: `{word}` does not close this block"
            )
            index += 3 if follows == ":" else 1
        elif word in CONSTRAINTS:
            last = index
            depth = 0
            while last < count and not (tokens[last][0] == ";" and depth == 0):
                depth += {"(": 1, ")": -1}.get(tokens[last][0], 0)
                last += 1
            assert last < count, f"{where(index)}: {word} without a terminating ';'"
            guards = [guard for frame in frames for guard in frame[1]] + pending
            untracked = [guard for guard, tracked in guards if not tracked]
            assert not untracked, (
                f"{where(index)}: {word} sits under `{untracked[-1]}`, which this read "
                "does not follow; extend scan_assumptions before moving an assumption "
                "there"
            )
            found.append(
                " ".join([guard for guard, _ in guards] + [span(index, last + 1)])
            )
            pending.clear()
            index = last + 1
        else:
            index += 1
    assert not frames, f"{origin}: {len(frames)} blocks are never closed"
    return found


def effective_assumptions(path: Path, defines: set[str]) -> list[str]:
    """Return the assume statements that remain when only ``defines`` are set.

    Each is prefixed with the process and the ``if (...)`` conditions around it.
    """
    return scan_assumptions(active_source(path, defines), path.name)


# What a read command may carry. Each option is one this read understands; another
# could change the text, the defines or the checks without the read noticing.
READ_FLAGS = {"-formal", "-sv", "--single-unit"}
READ_VALUED = {"-D", "--top", "--blackboxed-module"}
MACRO_TESTED = re.compile(
    r"`[ \t]*(?:ifdef|ifndef|elsif)[ \t]+([A-Za-z_][A-Za-z0-9_$]*)"
)
MACRO_SET = re.compile(r"`[ \t]*(?:define|undef)[ \t]+([A-Za-z_][A-Za-z0-9_$]*)")


def section(sby_text: str, name: str) -> str:
    """Return the body of the ``[name]`` section of a ``.sby`` file."""
    found = re.search(rf"^\[{name}\]\n(.*?)(?=^\[|\Z)", sby_text, re.M | re.S)
    assert found, f"the .sby file has no [{name}] section"
    return found[1]


def script_reads(sby_text: str, task: str | None) -> list[str]:
    """Return the read commands that ``task`` runs from a ``.sby`` script, in order.

    A tag before a colon selects the tasks that run a line. A script line that sets
    defines outside a read command would be invisible to this read, so it fails.
    """
    reads = []
    for line in section(sby_text, "script").splitlines():
        found = re.fullmatch(r"\s*(?:([~\w]+(?: +[~\w]+)*):\s+)?(\S.*?)\s*", line)
        if found is None or found[2].startswith("#"):
            continue
        tags, command = found[1], found[2]
        assert not tags or "~" not in tags, f"{line!r}: negated task tags are not read"
        assert "verilog_defines" not in command, (
            f"{line!r}: sets defines outside a read"
        )
        if command.split()[0].startswith("read") and (
            tags is None or task in tags.split()
        ):
            reads.append(command)
    return reads


def read_options(command: str) -> tuple[set[str], list[str]]:
    """Return the -D names and the files of a read command, failing on any other option."""
    words = iter(command.split())
    assert next(words) in ("read", "read_slang"), f"{command!r}: not a read command"
    defines: set[str] = set()
    files: list[str] = []
    for word in words:
        if word in READ_FLAGS or re.fullmatch(r"-G\w+=\S+", word):
            continue
        if word in READ_VALUED:
            value = next(words, "")
            assert value, f"{command!r}: {word} has no value"
            if word == "-D":
                defines.add(value.split("=")[0])
        elif word.startswith("-D") and len(word) > 2:
            defines.add(word[2:].split("=")[0])
        elif word.startswith("-"):
            raise AssertionError(
                f"{command!r}: the option {word} is not one this read follows"
            )
        else:
            assert word.endswith((".sv", ".svh")), (
                f"{command!r}: {word} is no source file"
            )
            files.append(word)
    return defines, files


def listed_files(sby_text: str) -> dict[str, Path]:
    """Return the path of each file a ``.sby`` file lists under ``[files]``, by name."""
    paths = {}
    for entry in section(sby_text, "files").splitlines():
        words = entry.split()
        if words:  # either `path` or `name path`
            name = words[0] if len(words) > 1 else Path(words[0]).name
            paths[name] = FORMAL / words[-1]
    return paths


def read_session(
    sby_text: str, task: str | None, last: str
) -> tuple[set[str], list[Path]]:
    """Return the -D defines of the read that holds ``last`` and the files read before it.

    The built-in frontend carries a ``define`` from each file to the files read after
    it, and ``read_slang --single-unit`` does so within one command, so the files in
    front of ``last`` can change what it sees. A ``-D`` flag reaches only its own read.
    """
    reads = [read_options(command) for command in script_reads(sby_text, task)]
    holders = [index for index, (_, files) in enumerate(reads) if last in files]
    assert len(holders) == 1, f"{last} must be read by one command, not {len(holders)}"
    defines, files = reads[holders[0]]
    names = [name for _, before in reads[: holders[0]] for name in before]
    names += files[: files.index(last)]
    paths = listed_files(sby_text)
    missing = [name for name in [*names, last] if name not in paths]
    assert not missing, f"the script reads {missing} but lists no such file"
    return defines, [paths[name] for name in names]


def session(sby: str, task: str | None, last: str) -> tuple[set[str], list[Path]]:
    """Return ``read_session`` for ``sby`` under ``formal/``."""
    return read_session((FORMAL / sby).read_text(), task, last)


def check_shared_macros(unit: Path, earlier: list[Path]) -> None:
    """Fail when ``unit`` tests a macro that a file read before it defines or undefines.

    The frontends carry a ``define`` from one file to the next, so a guard in ``unit``
    could depend on a macro this read never sees. Every ``define`` and ``undef``
    counts, whether or not the lines around it are active.
    """

    def code(path: Path) -> str:
        return STRING_OR_COMMENT.sub(
            lambda found: blank(found.group()), lexical_text(path)
        )

    touched: dict[str, str] = {}
    for path in earlier:
        for name in MACRO_SET.findall(code(path)):
            touched.setdefault(name, path.name)
    shared = sorted(set(MACRO_TESTED.findall(code(unit))) & touched.keys())
    assert not shared, (
        f"{unit.name} tests "
        + ", ".join(f"`{name}` ({touched[name]} sets it)" for name in shared)
        + ", and a file read ahead of it can define a macro this read never sees; "
        "test only macros that the task's -D flags set"
    )


def assert_environment(found: list[str], recorded: list[str], name: str) -> None:
    """Fail with the assumptions that ``name`` gained and lost."""
    gained = Counter(found) - Counter(recorded)
    lost = Counter(recorded) - Counter(found)
    assert not gained and not lost, (
        f"the {name} environment changed: gained {sorted(gained.elements())}, lost "
        f"{sorted(lost.elements())}; update the recorded list and the matching row "
        "of formal/README.md together"
    )


def check_decode(vector: Path) -> None:
    """Check the decode tasks of ``vec_head_admission`` against reset only."""
    defines, earlier = session("vec_head_admission.sby", "decode", "vec_head_mmu.sv")
    assert defines == {"VEC_HEAD_MMU_DECODE_CACHE_PROOF"}
    head = vector / "vec_head_mmu.sv"
    check_shared_macros(head, earlier)
    assert_environment(
        effective_assumptions(head, defines | FRONTEND_DEFINES),
        DECODE_ASSUMES,
        "decode",
    )


def check_issue(vector: Path) -> None:
    """Check ``vec_issue_admission`` against reset only, with and without FORMAL."""
    defines, earlier = session("vec_issue_admission.sby", None, "vec_unit.sv")
    assert "VEC_UNIT_ISSUE_ADMISSION_PROOF" in defines
    unit = vector / "vec_unit.sv"
    check_shared_macros(unit, earlier)
    for extra in (set(), {"FORMAL"}):
        assert_environment(
            effective_assumptions(unit, defines | extra), ISSUE_ASSUMES, "issue"
        )


def check_overlap(vector: Path) -> None:
    """Check the overlap tasks of ``vec_head_admission`` against the recorded list."""
    defines, earlier = session("vec_head_admission.sby", "overlap", "vec_head_mmu.sv")
    assert defines == {"VEC_HEAD_MMU_PREPARE_PROOF", "VEC_HEAD_MMU_ADMISSION_PROOF"}
    head = vector / "vec_head_mmu.sv"
    check_shared_macros(head, earlier)
    assert_environment(
        effective_assumptions(head, defines | FRONTEND_DEFINES),
        OVERLAP_ASSUMES,
        "overlap",
    )


def unit_stride_name(word: str) -> str:
    """Name an unmasked unit-stride vector load or store word as the README does."""
    bits = int(word, 16)
    assert bits >> 20 == 0x020, f"{word} is not an unmasked unit-stride access"
    assert bits & 0x7F in (0x07, 0x27), f"{word} is not a vector load or store"
    eew = {0: 8, 5: 16, 6: 32, 7: 64}[(bits >> 12) & 7]
    kind = "vle" if bits & 0x7F == 0x07 else "vse"
    return f"{kind}{eew}.v v{(bits >> 7) & 31},({ABI_NAMES[(bits >> 15) & 31]})"


def overlap_claims(recorded: list[str]) -> list[str]:
    """Return the phrases the README row must use for the values ``recorded`` pins."""
    text = " ".join(recorded)

    def pick(pattern: str) -> tuple[str, ...]:
        found = re.findall(pattern, text)
        assert len(found) == 1, f"{pattern!r} matches {len(found)} times in {text!r}"
        return found[0] if isinstance(found[0], tuple) else (found[0],)

    (tag,) = pick(r"\bi_head_tag == (\d+)")
    (vl,) = pick(r"\bi_vl == (\d+)")
    (vstart,) = pick(r"\bi_vstart == (\d+)")
    (vtype_hex,) = pick(r"\bi_vtype == 9'h([0-9a-fA-F]+)")
    translated, bare = pick(r"f_translated \? 64'h([0-9a-f]+) : 64'h([0-9a-f]+)")
    (ppn,) = pick(r"\bi_walk_resp\.ppn == 44'h([0-9a-f]+)")
    (level,) = pick(r"\bi_walk_resp\.level == (\d+)")
    store, load = pick(r"f_decode_store \? 32'h([0-9a-f]+) : 32'h([0-9a-f]+)")
    vtype = int(vtype_hex, 16)
    assert vtype & 7 < 4, f"vtype {vtype_hex} has a fractional LMUL; name it in the row"
    return [
        f"one head at tag {tag}",
        f"`{unit_stride_name(load)}` or `{unit_stride_name(store)}`",
        f"`vl` {vl}, e{8 << ((vtype >> 3) & 7)}/m{1 << (vtype & 7)}, `vstart` {vstart}",
        f"(`0x{bare}` Bare, `0x{translated}` translated)",
        f"one PPN (`0x{ppn}`), level {level}",
    ]


def check_readme(readme: str, recorded: list[str] | None = None) -> None:
    """Check the admission rows of ``readme`` against the recorded environments."""
    rows = {
        line.split("|")[1].strip(): line
        for line in readme.splitlines()
        if line.startswith("| `vec_head_admission`")
        or line.startswith("| `vec_issue_admission`")
    }
    head = rows["`vec_head_admission`"]
    claims = [*README_HEAD_CLAIMS, *overlap_claims(recorded or OVERLAP_ASSUMES)]
    for claim in claims:
        assert claim in head, (
            f"the vec_head_admission row of formal/README.md lacks {claim!r}"
        )
    assert "assume only reset" in rows["`vec_issue_admission`"], (
        "the vec_issue_admission row of formal/README.md must say the task assumes "
        "only reset"
    )


def test_decode_tasks_assume_only_reset() -> None:
    """The decode proofs run with free inputs: reset is the only assumption."""
    check_decode(VECTOR)


def test_issue_admission_assumes_only_reset() -> None:
    """The issue proof feeds the queue freely; blackboxed units drive free outputs."""
    check_issue(VECTOR)


def test_overlap_tasks_stay_pinned_to_the_documented_head() -> None:
    """The overlap proofs keep the narrow environment formal/README.md describes."""
    check_overlap(VECTOR)


def test_readme_describes_both_environments() -> None:
    """Keep the narrow overlap head, with its values, named next to the proofs it limits."""
    check_readme((FORMAL / "README.md").read_text())


def staged_head(tmp_path: Path, old: str, new: str) -> Path:
    """Write ``vec_head_mmu.sv`` with one fragment replaced and return its directory."""
    text = (VECTOR / "vec_head_mmu.sv").read_text()
    assert text.count(old) == 1, f"{old!r} must occur once in vec_head_mmu.sv"
    (tmp_path / "vec_head_mmu.sv").write_text(text.replace(old, new, 1))
    return tmp_path


FLUSH = "    if (f_cdb_q) assume (!i_flush_all);\n"
COMMIT = "    assume (i_commit_tag == 3 && !i_commit_exception);\n"
# The same assumption sits in other proof blocks; the comment after it is unique.
COMMIT_ANCHOR = (
    COMMIT
    + "    // Ordinary flush may discard only work that has not completed on CDB.\n"
)
CHANGED = "the overlap environment changed"
# Edits to the overlap proof block, each of which changes what the proof may see,
# with the failure each must produce.
OVERLAP_EDITS = {
    "vl": (
        "i_head_vmt_idx == 1 && i_vl == 4",
        "i_head_vmt_idx == 1 && i_vl == 8",
        CHANGED,
    ),
    "dropped_flush_guard": (FLUSH, "    assume (!i_flush_all);\n", CHANGED),
    "combined_guard": (
        FLUSH,
        "    if (f_translated && f_cdb_q) assume (!i_flush_all);\n",
        CHANGED,
    ),
    "outer_guard": (
        FLUSH,
        "    if (f_translated) begin\n      if (f_cdb_q) assume (!i_flush_all);\n    end\n",
        CHANGED,
    ),
    "guarded_commit_tag": (
        COMMIT_ANCHOR,
        "    if (f_cdb_q) begin\n"
        "      assume (i_commit_tag == 3 && !i_commit_exception);\n"
        "    end\n" + COMMIT_ANCHOR[len(COMMIT) :],
        CHANGED,
    ),
    "guarded_by_single_statement": (
        COMMIT_ANCHOR,
        "    if (f_cdb_q) if (f_fault) assume (i_commit_tag == 3 && !i_commit_exception);\n"
        + COMMIT_ANCHOR[len(COMMIT) :],
        CHANGED,
    ),
    "else_branch": (
        FLUSH,
        "    if (!f_cdb_q) begin\n    end else begin\n      assume (!i_flush_all);\n    end\n",
        "sits under `else`",
    ),
    "case_item": (
        FLUSH,
        "    case (f_cdb_q)\n      1'b1: assume (!i_flush_all);\n      default: ;\n    endcase\n",
        "sits under `case`",
    ),
    "loop": (
        FLUSH,
        "    for (int i = 0; i < 1; i++) if (f_cdb_q) assume (!i_flush_all);\n",
        "sits under `for`",
    ),
    "process": (
        "  always_comb begin\n    assume (i_prepare_enable && i_vrf_read_grant);",
        "  always @* begin\n    assume (i_prepare_enable && i_vrf_read_grant);",
        CHANGED,
    ),
    "added_assumption": (
        COMMIT_ANCHOR,
        COMMIT + "    assume (!i_unc_resp_valid);\n" + COMMIT_ANCHOR[len(COMMIT) :],
        CHANGED,
    ),
    # The preprocessor forms that a line-by-line read of directives used to lose.
    "guard_on_a_directive_line": (
        FLUSH,
        "`ifdef FORMAL if (f_translated) begin\n" + FLUSH + "`endif end\n",
        "shares its line",
    ),
    "end_on_a_directive_line": (
        FLUSH,
        "    if (f_translated) begin\n" + FLUSH + "`ifdef FORMAL end\n`endif\n",
        "shares its line",
    ),
    "guard_from_a_local_macro": (
        FLUSH,
        "`define FROST_REVIEW_TRANSLATED_ONLY if (f_translated)\n"
        "    `FROST_REVIEW_TRANSLATED_ONLY begin\n  " + FLUSH + "    end\n"
        "`undef FROST_REVIEW_TRANSLATED_ONLY\n",
        "uses `define`",
    ),
    "assumption_enabled_by_a_local_define": (
        FLUSH,
        FLUSH + "`define FROST_REVIEW_EXTRA_CONSTRAINT\n"
        "`ifdef FROST_REVIEW_EXTRA_CONSTRAINT\n    assume (f_translated);\n"
        "`endif\n`undef FROST_REVIEW_EXTRA_CONSTRAINT\n",
        "uses `define`",
    ),
    "condition_from_a_macro": (
        FLUSH,
        "    if (`FROST_REVIEW_FLUSH_CONDITION) assume (!i_flush_all);\n",
        "uses `FROST_REVIEW_FLUSH_CONDITION`",
    ),
    "assumption_from_a_macro": (
        FLUSH,
        FLUSH + "    `FROST_REVIEW_EXTRA_ASSUMPTION;\n",
        "uses `FROST_REVIEW_EXTRA_ASSUMPTION`",
    ),
    # `read -formal` defines YOSYS itself, so a guard on it is taken and a
    # statement under `ifndef` is not.
    "guard_on_a_frontend_macro": (
        FLUSH,
        "`ifdef YOSYS\n    if (f_translated) begin\n`endif\n"
        + FLUSH
        + "`ifdef YOSYS\n    end\n`endif\n",
        CHANGED,
    ),
    "assumption_dropped_by_a_frontend_macro": (
        FLUSH,
        "`ifndef YOSYS\n" + FLUSH + "`endif\n",
        CHANGED,
    ),
    # The built-in frontend carries a `define from riscv_pkg.sv, which it reads
    # first, into vec_head_mmu.sv.
    "guard_on_a_macro_from_an_earlier_file": (
        FLUSH,
        "`ifdef FROST_PMA_CACHED_BASE\n    if (f_translated) begin\n`endif\n"
        + FLUSH
        + "`ifdef FROST_PMA_CACHED_BASE\n    end\n`endif\n",
        r"tests `FROST_PMA_CACHED_BASE` \(riscv_pkg.sv sets it\)",
    ),
}


@pytest.mark.parametrize("edit", sorted(OVERLAP_EDITS))
def test_overlap_pin_rejects_a_changed_environment(tmp_path: Path, edit: str) -> None:
    """Fail on each edit that changes an assumption or what it sits under."""
    old, new, failure = OVERLAP_EDITS[edit]
    vector = staged_head(tmp_path, old, new)
    with pytest.raises(AssertionError, match=failure):
        check_overlap(vector)


def test_overlap_pin_reports_the_nested_guard(tmp_path: Path) -> None:
    """Name both the assumption that appeared and the one that disappeared."""
    old, new, _ = OVERLAP_EDITS["outer_guard"]
    vector = staged_head(tmp_path, old, new)
    with pytest.raises(AssertionError) as caught:
        check_overlap(vector)
    message = str(caught.value)
    assert "if (f_translated) if (f_cdb_q) assume (!i_flush_all);" in message
    assert "always_comb if (f_cdb_q) assume (!i_flush_all);" in message


@pytest.mark.parametrize(
    "new",
    [
        "    if (f_cdb_q)\n      assume (!i_flush_all);  // free until the CDB completes\n",
        "    if (f_cdb_q) begin\n      assume (!i_flush_all);\n    end\n",
        "    begin\n      if (f_cdb_q) assume (!i_flush_all);\n    end\n",
    ],
)
def test_overlap_pin_accepts_layout_and_block_edits(tmp_path: Path, new: str) -> None:
    """Keep passing when only comments, wrapping or begin/end around a guard change."""
    check_overlap(staged_head(tmp_path, FLUSH, new))


@pytest.mark.parametrize(
    "old, new",
    [
        (
            "    assume (i_rst == !f_decode_past);\n",
            "    assume (i_rst == !f_decode_past);\n    assume (i_vl == 4);\n",
        ),
        (
            "    assume (i_rst == !f_decode_past);\n",
            "    if (state_q == HM_IDLE) assume (i_rst == !f_decode_past);\n",
        ),
        (
            "    assume (i_rst == !f_decode_past);\n",
            "    if (f_decode_past) begin\n"
            "      assume (i_rst == !f_decode_past);\n"
            "    end\n",
        ),
        (
            "    assume (i_rst == !f_decode_past);\n",
            "`ifdef YOSYS\n    if (f_decode_past)\n`endif\n"
            "    assume (i_rst == !f_decode_past);\n",
        ),
    ],
)
def test_decode_pin_rejects_a_narrowed_environment(
    tmp_path: Path, old: str, new: str
) -> None:
    """Fail when a decode task gains an assumption or a condition on its reset."""
    vector = staged_head(tmp_path, old, new)
    with pytest.raises(AssertionError, match="the decode environment changed"):
        check_decode(vector)


def test_issue_pin_rejects_a_conditional_reset(tmp_path: Path) -> None:
    """Fail when the issue proof's reset assumption gains a condition."""
    old = "    assume (i_rst == !f_issue_past);\n"
    text = (VECTOR / "vec_unit.sv").read_text()
    assert text.count(old) == 1
    changed = text.replace(
        old, "    if (f_issue_past) assume (i_rst == !f_issue_past);\n"
    )
    (tmp_path / "vec_unit.sv").write_text(changed)
    with pytest.raises(AssertionError, match="the issue environment changed"):
        check_issue(tmp_path)


def read(tmp_path: Path, body: str, defines: set[str] | None = None) -> list[str]:
    """Return the assumptions of a small module written to ``tmp_path``."""
    path = tmp_path / "unit.sv"
    path.write_text(f"module unit;\n{body}\nendmodule\n")
    return effective_assumptions(path, defines or set())


def test_every_enclosing_condition_is_kept_in_order(tmp_path: Path) -> None:
    """Record the process and each `if` around an assume, through begin/end blocks."""
    body = """
      always_comb begin
        assume (a);
        if (b) begin
          if (c) assume (d);
          assume (e);
        end
        if (f) if (g) assume (h);
        assume (i);
      end
      always_ff @(posedge clk) begin : named
        if (!rst) begin : inner
          assume (j);
        end : inner
      end : named
      always @(*) assume (k);
      assume property (@(posedge clk) l);
    """
    assert read(tmp_path, body) == [
        "always_comb assume (a);",
        "always_comb if (b) if (c) assume (d);",
        "always_comb if (b) assume (e);",
        "always_comb if (f) if (g) assume (h);",
        "always_comb assume (i);",
        "always_ff @(posedge clk) if (!rst) assume (j);",
        "always @(*) assume (k);",
        "assume property (@(posedge clk) l);",
    ]


def test_statements_after_a_guarded_one_are_not_guarded(tmp_path: Path) -> None:
    """End the condition of a single statement at its semicolon."""
    body = """
      always_comb begin
        if (a) x = 1;
        assume (b);
        if (c) begin
          y = 2;
        end
        assume (d);
      end
    """
    assert read(tmp_path, body) == [
        "always_comb assume (b);",
        "always_comb assume (d);",
    ]


def test_text_that_looks_like_structure_is_ignored(tmp_path: Path) -> None:
    """Skip comments, strings and parenthesized groups when following blocks."""
    body = """
      always_comb begin
        // if (a) begin
        /* else begin */
        $display("end; else begin");
        if (f(begin_q, end_q)) y = z;
        assume (b);
      end
    """
    assert read(tmp_path, body) == ["always_comb assume (b);"]


def test_only_the_active_preprocessor_branch_is_read(tmp_path: Path) -> None:
    """Follow the defines through nested conditionals."""
    body = """
      always_comb begin
    `ifdef ONE
        assume (one);
    `elsif TWO
        assume (two);
    `else
        assume (other);
    `endif
    `ifndef ONE
        assume (not_one);
    `endif
      end
    """
    assert read(tmp_path, body, {"ONE"}) == ["always_comb assume (one);"]
    assert read(tmp_path, body, {"TWO"}) == [
        "always_comb assume (two);",
        "always_comb assume (not_one);",
    ]
    assert read(tmp_path, body) == [
        "always_comb assume (other);",
        "always_comb assume (not_one);",
    ]


@pytest.mark.parametrize(
    "body, construct",
    [
        ("always_comb if (a) x = 1; else assume (b);", "else"),
        (
            "always_comb begin if (a) begin end else if (c) begin assume (b); end end",
            "else",
        ),
        ("always_comb case (s) 1'b1: assume (b); default: ; endcase", "case"),
        ("always_comb unique case (s) 1'b1: begin assume (b); end endcase", "case"),
        ("always_comb for (int i = 0; i < 2; i++) assume (b[i]);", "for"),
        ("always_comb foreach (b[i]) begin assume (b[i]); end", "foreach"),
        ("always_comb while (a) assume (b);", "while"),
        ("always_comb repeat (2) assume (b);", "repeat"),
        ("initial forever assume (b);", "forever"),
        ("function automatic void f(); assume (b); endfunction", "function"),
        ("task automatic t(); assume (b); endtask", "task"),
        ("initial fork assume (b); join", "fork"),
    ],
)
def test_an_assume_under_an_unfollowed_construct_fails_closed(
    tmp_path: Path, body: str, construct: str
) -> None:
    """Refuse to record an assume whose condition the read cannot express."""
    with pytest.raises(AssertionError, match=f"sits under `{construct}`"):
        read(tmp_path, body)


def test_restrict_is_read_as_an_assume(tmp_path: Path) -> None:
    """Record ``restrict`` so a constraint written that way changes the list."""
    body = "always_comb if (a) restrict property (@(posedge clk) b);"
    assert read(tmp_path, body) == [
        "always_comb if (a) restrict property (@(posedge clk) b);"
    ]


def test_unfollowed_constructs_without_an_assume_are_harmless(tmp_path: Path) -> None:
    """Read past loops, cases and else branches that hold no assume."""
    body = """
      function automatic logic f(input logic a);
        case (a) 1'b0: f = 1'b1; default: f = 1'b0; endcase
      endfunction
      always_comb begin
        for (int i = 0; i < 4; i++) y[i] = i;
        if (a) x = 1; else x = 0;
        wait fork;
        assume (b);
      end
    """
    assert read(tmp_path, body) == ["always_comb assume (b);"]


@pytest.mark.parametrize(
    "body, message",
    [
        ('`include "more_assumptions.svh"', "uses `include`"),
        ("`define LEMMA(p) assume (p);", "uses `define`"),
        (
            "`define LEMMA(p) \\\n    assume (p);",
            "backslash outside a string or comment",
        ),
        ("`define QUIET(p) begin p", "uses `define`"),
        ("`undef LEMMA", "uses `undef`"),
        ("`timescale 1ns/1ps", "uses `timescale`"),
        ("always_comb `WRAP(assume (a))", "uses `WRAP`"),
        ("always_comb `WRAP(restrict property (a))", "uses `WRAP`"),
        ("always_comb if (`GUARD) assume (a);", "uses `GUARD`"),
        ("always_comb assume (`CONDITION);", "uses `CONDITION`"),
        (
            "always_comb begin `ifdef_not_a_directive end",
            "uses `ifdef_not_a_directive`",
        ),
        ("always_comb begin assume (a);", "never closed"),
        ("always_comb assume (a); end", "closes nothing"),
        ("always_comb begin assume (a); endcase", "does not close"),
        ("always_comb assume (a", "terminating ';'"),
        ("always_comb if (assume (a)) x = 1;", "inside parentheses"),
        ("always_comb x = f(restrict property (a));", "inside parentheses"),
        ("always_comb if (a begin x = 1; end", "unbalanced parentheses"),
    ],
)
def test_unreadable_text_fails_closed(tmp_path: Path, body: str, message: str) -> None:
    """Fail on text that could hide an assume or leaves the block structure unclear."""
    with pytest.raises(AssertionError, match=message):
        read(tmp_path, body)


UNSPLIT = {
    # A control character ends a `//` comment in some tools and not in others.
    "carriage_return": ("wire a; // note\rassume (a);\n", "control character"),
    "form_feed": ("wire a;\fassume (a);\n", "control character"),
    "vertical_tab": ("wire a;\vassume (a);\n", "control character"),
    "nul": ("wire a;\x00assume (a);\n", "control character"),
    # An escaped identifier may hold `//` or `/*`, so the text after it is code.
    "escaped_identifier": ("wire \\hidden// ; wire b;\n", "backslash outside a string"),
    "escaped_block_comment": (
        "wire \\hidden/* ; wire b;\n",
        "backslash outside a string",
    ),
    "escaped_string_start": ('wire \\q" ; wire b; "\n', "backslash outside a string"),
    "continued_line": ("wire a = b \\\n  | c;\n", "backslash outside a string"),
    # Comments that tell Yosys and slang to skip the text between two of them.
    "synopsys_line": ("// synopsys translate_off\n", "translate_off or translate_on"),
    "synthesis_line": ("// synthesis translate_on\n", "translate_off or translate_on"),
    "synopsys_block": (
        "/* synopsys translate_off */\n",
        "translate_off or translate_on",
    ),
    "pragma_line": ("// pragma translate_off\n", "translate_off or translate_on"),
    "upper_case": ("// SYNOPSYS TRANSLATE_OFF\n", "translate_off or translate_on"),
    "after_prose": (
        "// guard below, translate_off by hand\n",
        "translate_off or translate_on",
    ),
}


@pytest.mark.parametrize("region", ["active", "inactive"])
@pytest.mark.parametrize("kind", sorted(UNSPLIT))
def test_text_the_tools_may_split_differently_fails(
    tmp_path: Path, kind: str, region: str
) -> None:
    """Refuse a control character, an escaped identifier or a skip comment anywhere."""
    body, failure = UNSPLIT[kind]
    if region == "inactive":
        body = f"`ifdef NEVER\n{body}`endif\n"
    with pytest.raises(AssertionError, match=failure):
        read(tmp_path, body)


@pytest.mark.parametrize(
    "text",
    [
        "// the synopsys manual describes translating it",
        "// SYNTHESIS defined; simulation checks it once a reset has been seen.",
        "// Yosys does not support this inside always_comb.",
        "/* a synthesis-friendly form */",
        "// synopsyscheck",
        "// translate the address, then check it",
        '// "a\\b" in a comment and a \\ too',
        "/* e\\f */",
    ],
)
def test_a_comment_that_only_mentions_a_tool_is_read(tmp_path: Path, text: str) -> None:
    """Keep reading past prose comments, including backslashes inside them."""
    assert read(tmp_path, f"{text}\nalways_comb assume (a);") == [
        "always_comb assume (a);"
    ]


def test_a_string_holding_a_skip_comment_or_a_backslash_is_read(tmp_path: Path) -> None:
    """Strings are text: nothing inside one starts a comment or an escaped identifier."""
    body = (
        'string s = "// synopsys translate_off\\n";\n'
        'string t = "a\\"b";\nalways_comb assume (a);'
    )
    assert read(tmp_path, body) == ["always_comb assume (a);"]


def test_the_earlier_files_are_read_with_the_same_care(tmp_path: Path) -> None:
    """Fail when a file read first hides a `define behind an escaped identifier."""
    early = tmp_path / "early.sv"
    early.write_text("module early;\nwire \\hidden// `define GATE\nendmodule\n")
    unit = tmp_path / "unit.sv"
    unit.write_text("module unit;\n`ifdef GATE\n`endif\nendmodule\n")
    with pytest.raises(AssertionError, match="backslash outside a string"):
        check_shared_macros(unit, [early])


def test_inactive_includes_and_macros_are_ignored(tmp_path: Path) -> None:
    """Only the active text can hide an assume."""
    body = """
    `ifdef OTHER
    `include "more_assumptions.svh"
    `define LEMMA(p) assume (p);
    `LEMMA(x)
    `undef LEMMA
    `endif
      always_comb assume (a);
    """
    assert read(tmp_path, body) == ["always_comb assume (a);"]


def test_scan_assumptions_refuses_a_backtick_itself() -> None:
    """Fail on a backtick in the text it is given, whoever prepared that text."""
    with pytest.raises(AssertionError, match="uses `FOO`"):
        scan_assumptions("always_comb `FOO assume (a);", "unit.sv")


@pytest.mark.parametrize(
    "body",
    [
        "`ifdef A always_comb assume (a);\n`endif",
        "`ifdef A\n`endif always_comb assume (a);",
        "`ifdef A\n`else always_comb assume (a);\n`endif",
        "`ifdef A\n`elsif B always_comb assume (a);\n`endif",
        "always_comb begin `ifdef A\n`endif end",
        "`ifdef\n`endif",
        "`ifndef\n`endif",
        "`ifdef A\n`elsif\n`endif",
        "`ifdef A B\n`endif",
        "`ifdef (A || B)\n`endif",
        "` ifdef A\n`endif",
        "`ifdef A\n`else B\n`endif",
        "`ifdef A\n`endif B",
        "`ifdef A `endif",
        "`ifdef A\n`endif `ifdef B\n`endif",
    ],
)
@pytest.mark.parametrize("defines", [set(), {"A"}])
def test_a_conditional_directive_must_stand_alone_on_its_line(
    tmp_path: Path, body: str, defines: set[str]
) -> None:
    """Refuse text beside a directive: the lines are blanked whole, so it would be lost."""
    with pytest.raises(AssertionError, match="shares its line"):
        read(tmp_path, body, defines)


@pytest.mark.parametrize(
    "body",
    [
        "always_comb assume (hidden); `endif",
        "always_comb assume (hidden); `else",
        "x = 1; `ifdef B",
        "`define CLOSE `endif",
        "`define OPEN `ifdef B",
        "`define BRANCH(p) `elsif p",
    ],
)
def test_a_stray_directive_in_an_inactive_region_is_refused(
    tmp_path: Path, body: str
) -> None:
    """Refuse a directive that real preprocessors honor but the line read would skip.

    A preprocessor ends the skipped block at a mid-line ``endif``, so the assumption
    after it is live there; a read that looks only at directive lines would still be
    skipping.
    """
    wrapped = f"`ifdef NEVER\n{body}\nalways_comb assume (a);\n`endif"
    with pytest.raises(AssertionError, match="shares its line"):
        read(tmp_path, wrapped)


def test_directive_words_in_strings_and_comments_are_text(tmp_path: Path) -> None:
    """Skip the directives that strings and comments only mention."""
    body = """
      always_comb begin
        $display("`ifdef A `define B `endif");
        // `ifdef A
        /* `endif
           `else */
        assume (a);
      end
    """
    assert read(tmp_path, body) == ["always_comb assume (a);"]


@pytest.mark.parametrize("defines", [set(), {"A"}])
def test_standalone_directives_with_trailing_comments_are_accepted(
    tmp_path: Path, defines: set[str]
) -> None:
    """Accept a directive that is followed only by a comment, as RTL writes them."""
    body = """
    `ifdef A  // taken
      always_comb assume (one);
    `else     /* not taken */
      always_comb assume (other);
    `endif    // A
    """
    expected = "one" if defines else "other"
    assert read(tmp_path, body, defines) == [f"always_comb assume ({expected});"]


def test_decode_pin_rejects_a_local_macro(tmp_path: Path) -> None:
    """Fail when a decode task defines a macro beside its reset assumption."""
    old = "    assume (i_rst == !f_decode_past);\n"
    new = "`define FROST_REVIEW_NARROW assume (i_vl == 4)\n" + old
    with pytest.raises(AssertionError, match="uses `define`"):
        check_decode(staged_head(tmp_path, old, new))


def test_issue_pin_rejects_a_local_macro(tmp_path: Path) -> None:
    """Fail when the issue task gains a macro use beside its reset assumption."""
    old = "    assume (i_rst == !f_issue_past);\n"
    text = (VECTOR / "vec_unit.sv").read_text()
    assert text.count(old) == 1
    (tmp_path / "vec_unit.sv").write_text(
        text.replace(old, "    `FROST_REVIEW_NARROW;\n" + old)
    )
    with pytest.raises(AssertionError, match="uses `FROST_REVIEW_NARROW`"):
        check_issue(tmp_path)


def test_real_scripts_name_the_files_each_read_follows() -> None:
    """Resolve the files that each task reads ahead of the file it is scanned for."""
    defines, earlier = session("vec_issue_admission.sby", None, "vec_unit.sv")
    names = [path.name for path in earlier]
    assert {"SYNTHESIS", "VEC_UNIT_ISSUE_ADMISSION_PROOF"} <= defines
    assert names[:2] == ["riscv_pkg.sv", "ma_pkg.sv"]
    assert "vec_head_mmu.sv" in names
    assert "vec_unit.sv" not in names
    assert all(path.is_file() for path in earlier)
    for task in ("decode", "overlap"):
        _, earlier = session("vec_head_admission.sby", task, "vec_head_mmu.sv")
        assert [path.name for path in earlier] == ["riscv_pkg.sv", "ma_pkg.sv"]
    with pytest.raises(AssertionError, match="must be read by one command, not 0"):
        session("vec_issue_admission.sby", None, "missing.sv")


SCRIPT = """[tasks]
a
b

[script]
read -formal -sv one.sv two.sv
a: read -formal -D GATE -DLEVEL=2 -D MODE=3 -sv three.sv
b: read -formal -DOTHER -sv four.sv
hierarchy -top three

[files]
../x/one.sv
../x/two.sv
../x/three.sv
../x/four.sv
free.ys
"""


def listed(*names: str) -> list[Path]:
    """Return the paths SCRIPT lists for ``names``."""
    return [FORMAL / "../x" / name for name in names]


@pytest.mark.parametrize(
    "task, last, defines, earlier",
    [
        ("a", "three.sv", {"GATE", "LEVEL", "MODE"}, ["one.sv", "two.sv"]),
        ("b", "four.sv", {"OTHER"}, ["one.sv", "two.sv"]),
        ("a", "two.sv", set(), ["one.sv"]),
    ],
)
def test_a_read_session_names_its_defines_and_earlier_files(
    task: str, last: str, defines: set[str], earlier: list[str]
) -> None:
    """Take -D flags from the read that holds the file, and the files read first."""
    assert read_session(SCRIPT, task, last) == (defines, listed(*earlier))


@pytest.mark.parametrize(
    "line, failure",
    [
        ("read -formal -assume-asserts -sv one.sv", "option -assume-asserts"),
        ("read -formal -noassume -sv one.sv", "option -noassume"),
        ("read_slang --define-macro GATE one.sv", "option --define-macro"),
        ("read_slang -U GATE one.sv", "option -U"),
        ("read -formal -I inc -sv one.sv", "option -I"),
        ("read_slang -y lib one.sv", "option -y"),
        ("read -formal -sv one.sv two.txt", "two.txt is no source file"),
        ("read_verilog -sv one.sv", "not a read command"),
        ("read -formal -D", "-D has no value"),
        ("verilog_defines -DGATE", "sets defines outside a read"),
        ("a: verilog_defines -DGATE", "sets defines outside a read"),
        ("~b: read -formal -sv one.sv", "negated task tags"),
    ],
)
def test_a_script_line_the_read_does_not_follow_fails(line: str, failure: str) -> None:
    """Fail on an option, command or tag that could change what the tools read."""
    text = SCRIPT.replace("hierarchy -top three", line)
    with pytest.raises(AssertionError, match=failure):
        read_session(text, "a", "three.sv")


def test_a_file_the_script_does_not_list_fails() -> None:
    """Fail when a read names a file that [files] does not list."""
    text = SCRIPT.replace("one.sv two.sv\n", "one.sv two.sv nine.sv\n", 1)
    with pytest.raises(AssertionError, match=r"\['nine.sv'\] but lists no such file"):
        read_session(text, "a", "three.sv")


def test_a_file_read_by_two_commands_fails() -> None:
    """Fail when the scanned file is read twice: its first text may differ from its last."""
    text = SCRIPT.replace("hierarchy -top three", "read -formal -sv three.sv")
    with pytest.raises(AssertionError, match="not 2"):
        read_session(text, "a", "three.sv")


def test_issue_pin_rejects_a_macro_that_an_earlier_file_defines(tmp_path: Path) -> None:
    """Fail when vec_unit.sv branches on a macro that riscv_pkg.sv defines for the unit."""
    old = "    assume (i_rst == !f_issue_past);\n"
    text = (VECTOR / "vec_unit.sv").read_text()
    assert text.count(old) == 1
    guarded = (
        "`ifdef FROST_PMA_CACHED_BASE\n    if (f_issue_past)\n"
        + old
        + "`else\n"
        + old
        + "`endif\n"
    )
    unit = tmp_path / "vec_unit.sv"
    unit.write_text(text.replace(old, guarded))
    # Read alone, the macro is undefined, so the unguarded branch is the one seen.
    defines, _ = session("vec_issue_admission.sby", None, "vec_unit.sv")
    assert effective_assumptions(unit, defines) == ISSUE_ASSUMES
    with pytest.raises(
        AssertionError, match=r"tests `FROST_PMA_CACHED_BASE` \(riscv_pkg"
    ):
        check_issue(tmp_path)


@pytest.mark.parametrize(
    "setter",
    ["`define GATE", "`define GATE 1", "`define GATE(a) a", "`undef GATE"],
)
@pytest.mark.parametrize(
    "test",
    [
        "`ifdef GATE\n`endif\n",
        "`ifndef GATE\n`endif\n",
        "`ifdef OTHER\n`elsif GATE\n`endif\n",
        "`ifdef\tGATE\n`endif\n",
    ],
)
def test_a_macro_set_by_an_earlier_file_fails_when_the_unit_tests_it(
    tmp_path: Path, setter: str, test: str
) -> None:
    """Fail on every way a file read first can set a macro that the unit tests."""
    early = tmp_path / "early.sv"
    early.write_text(f"{setter}\nmodule early;\nendmodule\n")
    unit = tmp_path / "unit.sv"
    unit.write_text(f"module unit;\n{test}endmodule\n")
    with pytest.raises(AssertionError, match=r"tests `GATE` \(early.sv sets it\)"):
        check_shared_macros(unit, [early])


@pytest.mark.parametrize(
    "early_text, unit_text",
    [
        ("// `define GATE\nmodule early;\nendmodule\n", "`ifdef GATE\n`endif\n"),
        (
            'module early;\n  string s = "`define GATE";\nendmodule\n',
            "`ifdef GATE\n`endif\n",
        ),
        ("/* `undef GATE */\nmodule early;\nendmodule\n", "`ifndef GATE\n`endif\n"),
        ("`define OTHER\nmodule early;\nendmodule\n", "`ifdef GATE\n`endif\n"),
        ("`define GATE\nmodule early;\nendmodule\n", "// `ifdef GATE\nwire a;\n"),
        ("`define GATE\nmodule early;\nendmodule\n", "wire a;\n"),
    ],
)
def test_a_macro_the_unit_does_not_test_is_not_shared(
    tmp_path: Path, early_text: str, unit_text: str
) -> None:
    """Pass when the earlier files only mention a macro in text or set another one."""
    early = tmp_path / "early.sv"
    early.write_text(early_text)
    unit = tmp_path / "unit.sv"
    unit.write_text(f"module unit;\n{unit_text}endmodule\n")
    check_shared_macros(unit, [early])


def test_instruction_words_are_named_like_the_readme() -> None:
    """Decode the recorded load and store words into the names the README uses."""
    assert unit_stride_name("02056407") == "vle32.v v8,(a0)"
    assert unit_stride_name("02056427") == "vse32.v v8,(a0)"
    with pytest.raises(AssertionError, match="not an unmasked unit-stride access"):
        unit_stride_name("00056407")


def readme_with(old: str, new: str) -> str:
    """Return the README with one fragment of the head row replaced."""
    text = (FORMAL / "README.md").read_text()
    assert text.count(old) == 1, f"{old!r} must occur once in formal/README.md"
    return text.replace(old, new, 1)


README_EDITS: dict[str, tuple[str, str]] = {
    "vl": ("with `vl` 4, e32/m1, `vstart`", "with `vl` 8, e32/m1, `vstart`"),
    "element_width": ("`vl` 4, e32/m1, `vstart`", "`vl` 4, e64/m1, `vstart`"),
    "vstart": ("e32/m1, `vstart` 0", "e32/m1, `vstart` 1"),
    "tag": ("one head at tag 3", "one head at tag 4"),
    "load_word": ("`vle32.v v8,(a0)` or", "`vle64.v v8,(a0)` or"),
    "bare_base": ("`0x80000100` Bare", "`0x80000200` Bare"),
    "translated_base": ("`0x400100` translated", "`0x400200` translated"),
    "ppn": ("one PPN (`0x80000`)", "one PPN (`0x80001`)"),
    "level": ("PPN (`0x80000`), level 0", "PPN (`0x80000`), level 1"),
    "flush": (
        "a full flush is free only until the CDB completion",
        "a full flush is always free",
    ),
    "grant": (
        "The VRF read grant and prepare enable are always on",
        "The VRF read grant is always on",
    ),
    "preprocessor": (
        "It does not expand the preprocessor or tokenize like the tools",
        "It expands the preprocessor or tokenizes like the tools",
    ),
    "directive_shape": ("or lacks its one name", "or lacks a name"),
    "macros": (
        "any `define`, `undef`, `include` or macro use in the active text of the file it reads",
        "any `define` or `include` in the active text of the file it reads",
    ),
    "frontend_macros": (
        "the `FORMAL` and `YOSYS` macros that `read -formal` defines",
        "the `FORMAL` macro that `read -formal` defines",
    ),
    "shared_macros": (
        "a macro that the file tests and a file read before it defines or undefines",
        "a macro that the file tests and a file read before it defines",
    ),
    "lexing": (
        "an escaped identifier, a control character other than tab or newline, or a "
        "comment with `translate_off` or `translate_on`",
        "an escaped identifier or a control character other than tab or newline",
    ),
    "script_lines": (
        "or a read command with an option other than `-formal`, `-sv`, `-D`, `-G`, "
        "`--top`, `--single-unit` or `--blackboxed-module`, fails too",
        "fails too",
    ),
}


@pytest.mark.parametrize("edit", sorted(README_EDITS))
def test_readme_rejects_a_changed_overlap_value(edit: str) -> None:
    """Fail when the head row quotes a value or claim the environment does not have."""
    with pytest.raises(AssertionError, match="vec_head_admission row"):
        check_readme(readme_with(*README_EDITS[edit]))


def test_readme_follows_the_recorded_environment() -> None:
    """Fail when the recorded list moves to a new value and the README does not."""
    moved = [assumed.replace("i_vl == 4", "i_vl == 8") for assumed in OVERLAP_ASSUMES]
    assert moved != OVERLAP_ASSUMES
    with pytest.raises(AssertionError, match="`vl` 8"):
        check_readme((FORMAL / "README.md").read_text(), moved)


def test_readme_names_the_issue_proof_environment() -> None:
    """Fail when the issue row stops saying the task assumes only reset."""
    text = (FORMAL / "README.md").read_text()
    row = next(
        line for line in text.splitlines() if line.startswith("| `vec_issue_admission`")
    )
    assert row.count("assume only reset") == 1
    broken = text.replace(row, row.replace("assume only reset", "assume reset"))
    assert broken != text
    with pytest.raises(AssertionError, match="vec_issue_admission row"):
        check_readme(broken)
