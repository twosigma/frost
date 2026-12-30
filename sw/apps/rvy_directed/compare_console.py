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

"""Compare a directed program's console in a lane log with its reference.

A lane (tests/test_run_cocotb.py, rvy_directed_<program>) checks every boot
against FROST_EXPECTED_CONSOLE. This tool checks a saved lane log as well:
every run in the log, including any run whose banner line is missing or
damaged, must equal the reference console in full, and the number of runs
must match --expected-runs (or at least any run count reported by the log).

    compare_console.py [--expected-runs N] expected/purecap/jumps.console lane.log[.xz]

The exit status is 0 when the run count matches and every run equals the
reference, 1 when a run differs or the run count does not match, and 2 when
the reference is invalid or the log holds no program output.
"""

import argparse
import difflib
import lzma
import re
import sys
from pathlib import Path

MARKERS = ("<<PASS>>", "<<FAIL>>")
CHECK_PREFIXES = ("  PASS: ", "  FAIL: ")
RUN_REPORT_RE = re.compile(
    r"\d+\.\d+ns\s+(?:INFO|WARNING|ERROR)\s+\S+\s+Run (\d+) "
    r"(?:PASSED|FAILED|completed after)\b"
)
ALL_RUNS_RE = re.compile(r"=== All (\d+) run\(s\) completed successfully ===")


def read_text(path: Path) -> str:
    """Return the text of a log, which may be xz-compressed."""
    data = path.read_bytes()
    if path.suffix == ".xz":
        data = lzma.decompress(data)
    return data.decode("utf-8", errors="replace")


def reported_run_count(log: str) -> int:
    """Return the highest boot number reported by simulator log lines, or 0."""
    highest = 0
    for match in RUN_REPORT_RE.finditer(log):
        highest = max(highest, int(match.group(1)))
    for match in ALL_RUNS_RE.finditer(log):
        highest = max(highest, int(match.group(1)))
    return highest


def console_runs(log: str, first_line: str) -> list[list[str]]:
    """Return the console lines of each program run in a lane log.

    A run normally starts at a line equal to the program's first line and ends
    at its verdict. A missing or damaged banner does not hide a boot: check
    lines or a verdict marker seen outside a run start an unheaded run so the
    comparison reports the missing banner. The simulator's next message
    follows the verdict on the same line, because the program prints no
    newline after it; that tail is cut. A run that never reaches a verdict is
    returned as far as the next banner or the end of the log.
    """
    runs: list[list[str]] = []
    current: list[str] | None = None
    for line in log.splitlines():
        if current is None:
            if line == first_line or line.startswith(CHECK_PREFIXES):
                current = [line]
                continue
            marker = next((m for m in MARKERS if line.startswith(m)), None)
            if marker is not None:
                runs.append([marker])
            continue
        if line == first_line:
            runs.append(current)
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
    parser.add_argument(
        "--expected-runs",
        type=int,
        default=None,
        help="require exactly this many runs in the log",
    )
    parser.add_argument("expected", type=Path, help="reference console file")
    parser.add_argument("log", type=Path, help="lane log, plain or .xz")
    args = parser.parse_args(argv)

    if args.expected_runs is not None and args.expected_runs < 1:
        print(
            f"--expected-runs must be >= 1 (got {args.expected_runs})",
            file=sys.stderr,
        )
        return 2
    expected = read_text(args.expected).splitlines()
    if len(expected) < 2 or expected[-1] not in MARKERS:
        print(f"{args.expected}: incomplete reference", file=sys.stderr)
        return 2
    log_text = read_text(args.log)
    runs = console_runs(log_text, expected[0])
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
    reported = reported_run_count(log_text)
    if args.expected_runs is not None and len(runs) != args.expected_runs:
        print(
            f"{args.log}: found {len(runs)} run(s), expected {args.expected_runs}",
            file=sys.stderr,
        )
        status = 1
    elif reported > len(runs):
        print(
            f"{args.log}: found {len(runs)} run(s), log reports {reported}",
            file=sys.stderr,
        )
        status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
