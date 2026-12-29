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

"""Adapt generated riscv-torture assembly for FROST.

Wrap raw assembly in the generator's format with frost_header.S for startup
and frost_footer.S for signature output. Refuse every other kind of line:
preprocessor lines except the generator's includes, line continuations,
directives outside a short list, instructions outside .text, and statements
with characters the generator does not write, such as symbol assignments and
quoted labels.
generate_tests.py produces wrapped tests directly.

Usage:
    ./adapt_test.py input.S output.S
    ./adapt_test.py --batch raw_dir/ adapted_dir/
"""

import argparse
import re
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).parent.resolve()

_STRIP_LINES = frozenset(
    {
        '#include "riscv_test.h"',
        '#include "test_macros.h"',
        "RVTEST_CODE_BEGIN",
        "RVTEST_DATA_BEGIN",
        "RVTEST_DATA_END",
        "TEST_DATA",
        "_start:",
        ".globl _start",
        ".global _start",
    }
)
_STRIP_RV_RE = re.compile(r"^RVTEST_RV[A-Za-z0-9_]+$")
_HTIF_NAME_RE = re.compile(r"\b(?:tohost|fromhost)\b")
_HTIF_GLOBL_RE = re.compile(r"^\.(?:globl|global)[ \t]+(?:tohost|fromhost)$")
_HTIF_LABEL_RE = re.compile(r"^(tohost|fromhost):$")
_HTIF_STORAGE_RE = re.compile(r"^\.(?:dword|quad|8byte)[ \t]+0$")
_HTIF_INLINE_RE = re.compile(
    r"^(?:tohost|fromhost):[ \t]+\.(?:dword|quad|8byte)[ \t]+0$"
)
_HTIF_ALIGN_RE = re.compile(r"^\.(?:align[ \t]+3|balign[ \t]+8|p2align[ \t]+3)$")
_SECTION_ALLOW = (
    (re.compile(r"^\.text$"), ".text"),
    (re.compile(r"^\.data$"), ".data"),
    (
        re.compile(
            r'^\.section[ \t]+\.rodata(?:[ \t]*,[ \t]*"a"[ \t]*,[ \t]*@progbits)?$'
        ),
        ".rodata",
    ),
    (
        re.compile(
            r'^\.section[ \t]+\.tohost(?:[ \t]*,[ \t]*"aw"[ \t]*,[ \t]*@progbits)?$'
        ),
        ".tohost",
    ),
)
_DIRECTIVES = frozenset(
    {
        ".align",
        ".balign",
        ".p2align",
        ".globl",
        ".global",
        ".byte",
        ".half",
        ".2byte",
        ".word",
        ".4byte",
        ".dword",
        ".8byte",
        ".quad",
    }
)
_LEADING_LABEL_RE = re.compile(r"^(?:[A-Za-z0-9_.$]+:[ \t]*)+")
# What may follow the labels. A colon here would be a label in a spelling
# _LEADING_LABEL_RE does not match, with a directive hidden behind it.
_STATEMENT_RE = re.compile(r"[A-Za-z0-9_.$,()+\- \t]*")


def _strip_comments(line: str, in_block_comment: bool) -> tuple[str, bool]:
    """Return code outside comments and updated block-comment state.

    A '#' before any code starts a preprocessor line and is returned as "#".
    So is a '#' comment that contains '/*': the preprocessor ignores the '#'
    and opens a block comment there.
    """
    out: list[str] = []
    i = 0
    n = len(line)
    quote: str | None = None
    while i < n:
        ch = line[i]
        nxt = line[i + 1] if i + 1 < n else ""
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if quote is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == "#" and (not "".join(out).strip() or "/*" in line[i:]):
            return "#", in_block_comment
        if (ch == "/" and nxt == "/") or ch == "#":
            break
        out.append(ch)
        i += 1
    return "".join(out).strip(), in_block_comment


def _match_section(stripped: str) -> str | None:
    """Return the normalized section name for an allowed section directive."""
    for pattern, name in _SECTION_ALLOW:
        if pattern.match(stripped):
            return name
    return None


def _process_lines(lines: list[str]) -> tuple[list[str], int, str | None]:
    """Accept only the kinds of line the generator writes."""
    body_lines: list[str] = []
    current_sec = ".text"
    in_block_comment = False
    comment_start_line = 0
    expect_htif: tuple[int, str] | None = None

    for lineno, line in enumerate(lines, start=1):
        stripped = line.strip()

        if expect_htif is not None:
            if not in_block_comment and _HTIF_STORAGE_RE.match(stripped):
                expect_htif = None
                continue
            _, label = expect_htif
            return (
                [],
                lineno,
                f"expected single .dword/.quad/.8byte 0 after {label} label: {stripped or '<blank>'}",
            )

        if stripped.endswith("\\"):
            return [], lineno, f"unsupported line continuation: {stripped}"

        if not body_lines and not in_block_comment and not stripped:
            continue

        was_in_block = in_block_comment
        code, in_block_comment = _strip_comments(line, in_block_comment)
        if not was_in_block and in_block_comment:
            comment_start_line = lineno

        if not was_in_block and not in_block_comment:
            if stripped in _STRIP_LINES or _STRIP_RV_RE.match(stripped):
                continue

            if current_sec in {".data", ".rodata", ".tohost"}:
                if _HTIF_GLOBL_RE.match(stripped) or _HTIF_INLINE_RE.match(stripped):
                    continue
                if m := _HTIF_LABEL_RE.match(stripped):
                    expect_htif = (lineno, m.group(1))
                    continue

            if sec := _match_section(stripped):
                current_sec = sec
                body_lines.append(line)
                continue

        if code == "#":
            return [], lineno, f"unsupported preprocessor line: {stripped}"

        if _HTIF_NAME_RE.search(code):
            return [], lineno, f"unsupported HTIF line: {stripped}"

        if current_sec == ".tohost":
            if (
                not was_in_block
                and not in_block_comment
                and (not code or _HTIF_ALIGN_RE.match(stripped))
            ):
                body_lines.append(line)
                continue
            return [], lineno, f"unsupported line in .tohost section: {stripped}"

        for part in code.split(";"):
            statement = _LEADING_LABEL_RE.sub("", part.strip())
            word = statement.split(None, 1)[0] if statement else ""
            if word.startswith("."):
                if word not in _DIRECTIVES:
                    return [], lineno, f"unsupported directive: {stripped}"
            elif word and current_sec != ".text":
                return (
                    [],
                    lineno,
                    f"instructions must be in .text (got {current_sec}): {stripped}",
                )
            if not _STATEMENT_RE.fullmatch(statement):
                return [], lineno, f"unsupported statement: {stripped}"

        body_lines.append(line)

    if expect_htif is not None:
        label_line, label = expect_htif
        return [], label_line, f"missing .dword/.quad/.8byte 0 after {label} label"
    if in_block_comment:
        return [], comment_start_line, "unterminated block comment"

    return body_lines, 0, None


def adapt_test(input_path: Path, output_path: Path) -> bool:
    """Wrap a raw generator-format test with FROST startup and footer.

    Strip exact upstream startup markers and generator-form tohost/fromhost
    lines. Expand RVTEST_PASS, RVTEST_FAIL, RVTEST_CODE_END and ecall as
    assembler macros scoped to the body so labels and comments are handled
    by the assembler. Route fallthrough in .text to _torture_test_fail and
    reject any section or HTIF line outside the accepted format.
    """
    try:
        lines = input_path.read_text().splitlines()
    except OSError as e:
        print(f"Error reading {input_path}: {e}", file=sys.stderr)
        return False

    body_lines, error_lineno, error = _process_lines(lines)
    if error is not None:
        print(f"Error adapting {input_path}:{error_lineno}: {error}", file=sys.stderr)
        return False

    adapted = [
        "// Adapted riscv-torture test for FROST",
        f"// Original: {input_path.name}",
        "",
        '#include "frost_header.S"',
        "",
        "    .text",
        ".macro RVTEST_PASS",
        "    j _torture_test_end",
        ".endm",
        ".macro RVTEST_FAIL",
        "    j _torture_test_fail",
        ".endm",
        ".macro RVTEST_CODE_END",
        "    j _torture_test_fail",
        ".endm",
        ".macro ecall",
        "    j _torture_test_ecall",
        ".endm",
        "",
        "    .globl _torture_test_begin",
        "_torture_test_begin:",
        "",
        *body_lines,
        "",
        ".purgem ecall",
        ".purgem RVTEST_CODE_END",
        ".purgem RVTEST_FAIL",
        ".purgem RVTEST_PASS",
        "",
        "    .text",
        "    // Fallthrough without an explicit verdict is a failure",
        "    j _torture_test_fail",
        "",
        '#include "frost_footer.S"',
        "",
    ]

    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text("\n".join(adapted))
    except OSError as e:
        print(f"Error writing {output_path}: {e}", file=sys.stderr)
        return False

    return True


def main() -> int:
    """Adapt riscv-torture tests for FROST."""
    parser = argparse.ArgumentParser(
        description="Adapt riscv-torture tests for FROST",
    )
    parser.add_argument(
        "input",
        help="Input .S file or directory (with --batch)",
    )
    parser.add_argument(
        "output",
        help="Output .S file or directory (with --batch)",
    )
    parser.add_argument(
        "--batch",
        action="store_true",
        help="Process all .S files in input directory",
    )

    args = parser.parse_args()
    input_path = Path(args.input)
    output_path = Path(args.output)

    if args.batch:
        if not input_path.is_dir():
            print(f"Error: {input_path} is not a directory", file=sys.stderr)
            return 1

        output_path.mkdir(parents=True, exist_ok=True)
        test_files = sorted(input_path.glob("*.S"))
        if not test_files:
            print(f"No .S files found in {input_path}")
            return 1

        n_ok = 0
        n_err = 0
        for test_file in test_files:
            out_file = output_path / test_file.name
            if adapt_test(test_file, out_file):
                n_ok += 1
            else:
                n_err += 1
                print(f"  Failed: {test_file.name}")

        print(f"Adapted {n_ok} tests ({n_err} errors)")
        return 1 if n_err > 0 else 0

    if not input_path.is_file():
        print(
            f"Error: {input_path} is not a file (use --batch for a directory)",
            file=sys.stderr,
        )
        return 1

    if adapt_test(input_path, output_path):
        print(f"Adapted: {input_path} -> {output_path}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
