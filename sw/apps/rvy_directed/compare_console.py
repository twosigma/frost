#!/usr/bin/env python3

#    Copyright (c) 2026 John Goodacre.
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

"""Compare one clean directed program console file with its reference.

This tool compares one captured UART transcript. The live lane checks UART
output separately for each reset.

    compare_console.py [--profile P] expected/purecap/jumps.console jumps.console[.xz]

Exit status: 0 when the console equals the reference, 1 when it differs
(missing lines, extra lines, extra boots, wrong banner or wrong verdict), and
2 when the reference is incomplete or invalid (including interior verdicts)
or the input cannot be compared cleanly (empty file, interior verdict, or
simulator log messages present).
"""

import argparse
import difflib
import lzma
import re
import sys
from pathlib import Path

MARKERS = ("<<PASS>>", "<<FAIL>>")
CHECK_PREFIXES = ("  PASS: ", "  FAIL: ")
LOG_LINE_RE = re.compile(
    r"(?:\d+\.\d+(?:fs|ps|ns|us|ms|s)\s+(?:DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+"
    r"|=== All \d+ run\(s\) completed successfully ===)"
)


def read_text(path: Path) -> str:
    """Return the text of a console file, which may be xz-compressed."""
    data = path.read_bytes()
    if path.suffix == ".xz":
        data = lzma.decompress(data)
    return data.decode("utf-8", errors="replace")


def has_interior_verdict(lines: list[str]) -> bool:
    """Return True when a verdict marker appears before the final line."""
    return any(line.startswith(MARKERS) for line in lines[:-1])


def check_reference(lines: list[str], path: Path) -> str | None:
    """Return an error string if lines is not a complete reference console."""
    if len(lines) < 3:
        return f"{path}: incomplete reference (fewer than 3 lines)"
    if not any(line.startswith(CHECK_PREFIXES) for line in lines[1:-1]):
        return f"{path}: incomplete reference (no check lines)"
    if lines[-1] not in MARKERS:
        return f"{path}: incomplete reference (missing verdict marker)"
    if has_interior_verdict(lines):
        return f"{path}: invalid reference (verdict marker before final line)"
    return None


def main(argv: list[str] | None = None) -> int:
    """Compare one clean console file with one reference console."""
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        epilog=(
            "This tool compares one captured UART transcript. The live lane "
            "checks UART output separately for each reset."
        ),
    )
    parser.add_argument(
        "--profile",
        choices=("rvy0", "purecap", "hybrid", "hybridcap"),
        default=None,
        help="require expected/<profile>/... (or expected/ruled/...) to match",
    )
    parser.add_argument("expected", type=Path, help="reference console file")
    parser.add_argument("console", type=Path, help="single console file, plain or .xz")
    args = parser.parse_args(argv)

    if args.profile is not None:
        parent = args.expected.resolve().parent.name
        if parent not in (args.profile, "ruled"):
            print(
                f"{args.expected}: reference profile '{parent}' does not match "
                f"--profile '{args.profile}'",
                file=sys.stderr,
            )
            return 2

    expected = read_text(args.expected).splitlines()
    ref_error = check_reference(expected, args.expected)
    if ref_error is not None:
        print(ref_error, file=sys.stderr)
        return 2
    actual_text = read_text(args.console)
    actual = actual_text.splitlines()
    if not actual:
        print(f"{args.console}: cannot compare (empty console)", file=sys.stderr)
        return 2
    for number, line in enumerate(actual, start=1):
        if LOG_LINE_RE.search(line):
            print(
                f"{args.console}:{number}: cannot compare (simulator log text "
                "present; use the live lane for multi-boot logs)",
                file=sys.stderr,
            )
            return 2
    if has_interior_verdict(actual):
        print(
            f"{args.console}: cannot compare (verdict marker before final line; "
            "use the live lane for multi-boot logs)",
            file=sys.stderr,
        )
        return 2
    if actual == expected:
        print(f"{len(actual)} lines equal to {args.expected}")
        return 0
    print(f"{args.console}: differs from {args.expected}")
    for line in difflib.unified_diff(
        expected, actual, "expected", str(args.console), lineterm=""
    ):
        print(line)
    return 1


if __name__ == "__main__":
    sys.exit(main())
