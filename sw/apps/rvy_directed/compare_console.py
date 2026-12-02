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

"""Compare a directed program's console in a lane log with its reference.

A lane (tests/test_run_cocotb.py, rvy_directed_<program>) passes when the
program prints <<PASS>>. This check is stricter: every line the program
printed, in every run of the log, must equal the reference model's console in
expected/<profile>/<program>.console, so a check that was skipped or printed
twice is found as well.

    compare_console.py expected/purecap/jumps.console lane.log[.xz]

The exit status is 0 when the log holds at least one run and every run equals
the reference, 1 when a run differs, and 2 when the log holds no run.
"""

import argparse
import difflib
import lzma
import sys
from pathlib import Path

MARKERS = ("<<PASS>>", "<<FAIL>>")


def read_text(path: Path) -> str:
    """Return the text of a log, which may be xz-compressed."""
    data = path.read_bytes()
    if path.suffix == ".xz":
        data = lzma.decompress(data)
    return data.decode("utf-8", errors="replace")


def console_runs(log: str, first_line: str) -> list[list[str]]:
    """Return the console lines of each program run in a lane log.

    A run starts at a line equal to the program's first line and ends at its
    verdict. The simulator's next message follows the verdict on the same
    line, because the program prints no newline after it; that tail is cut.
    A run that never reaches a verdict is returned as far as the log goes.
    """
    runs: list[list[str]] = []
    current: list[str] | None = None
    for line in log.splitlines():
        if current is None:
            if line == first_line:
                current = [line]
            continue
        marker = next((m for m in MARKERS if line.startswith(m)), None)
        if marker is None:
            current.append(line)
            continue
        current.append(marker)
        runs.append(current)
        current = None
    if current is not None:
        runs.append(current)
    return runs


def main(argv: list[str] | None = None) -> int:
    """Compare every run in the log with the reference console."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("expected", type=Path, help="reference console file")
    parser.add_argument("log", type=Path, help="lane log, plain or .xz")
    args = parser.parse_args(argv)

    expected = read_text(args.expected).splitlines()
    if not expected:
        print(f"{args.expected}: empty reference", file=sys.stderr)
        return 2
    runs = console_runs(read_text(args.log), expected[0])
    if not runs:
        print(f"{args.log}: no run of the program found", file=sys.stderr)
        return 2
    status = 0
    for number, run in enumerate(runs, start=1):
        if run == expected:
            print(f"run {number}: {len(run)} lines equal to {args.expected}")
            continue
        status = 1
        print(f"run {number}: differs from {args.expected}")
        for line in difflib.unified_diff(
            expected, run, "expected", f"run {number}", lineterm=""
        ):
            print(line)
    return status


if __name__ == "__main__":
    sys.exit(main())
