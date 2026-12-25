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


"""Command line of the litmus suite.  Run it from ``verif/``.

``python3 -m smp.litmus.cli table [test ...]`` prints outcome tables in Markdown.

``python3 -m smp.litmus.cli export <directory>`` writes the base-ISA tests for herd7 and
the solver's results in the format of a herd7 log.

``python3 -m smp.litmus.cli compare <log> [path ...]`` compares a herd7 log with the
solver.  The paths hold the litmus files of the log.  Without a path, the log is one of
the suite.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

from . import herd
from .suite import SUITE, Litmus


def table(tests: Iterable[Litmus]) -> list[str]:
    """Return the outcomes of tests as the lines of a Markdown table."""
    lines = [
        "| Test | Observed values | Outcome in question | RVWMO | Allowed | Forbidden |",
        "|---|---|---|---|---|---|",
    ]
    for test in tests:
        cells = (
            f"`{test.name}`",
            " ".join(f"`{name}`" for name in test.observed),
            test.show(test.target),
            test.verdict,
            " ".join(map(test.show, test.allowed)),
            " ".join(map(test.show, test.forbidden)) or "none",
        )
        lines.append(f"| {' | '.join(cells)} |")
    return lines


def compare(log: Path, paths: Sequence[Path]) -> int:
    """Print how a herd7 log compares with the solver.  Return 0 if they agree."""
    sources = {test.name: test.source for test in SUITE.values()}
    if paths:
        sources = herd.read_sources(paths)
    results = herd.read_log(log.read_text())
    agree, unread, differences = herd.compare_log(results, sources)
    for name, reason in unread.items():
        print(f"{name}: not compared: {reason}")
    print(*differences, sep="\n", end="\n" if differences else "")
    print(f"{agree} of {len(results)} tests agree")
    return 0 if results and agree == len(results) else 1


def main(arguments: Sequence[str] | None = None) -> int:
    """Run one command.  Return the exit status."""
    parser = argparse.ArgumentParser(prog="python3 -m smp.litmus.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    tables = commands.add_parser("table", help="print outcome tables")
    tables.add_argument("test", nargs="*", help="a test's name; every test by default")
    export = commands.add_parser("export", help="write the base-ISA tests for herd7")
    export.add_argument("directory", type=Path)
    compared = commands.add_parser(
        "compare", help="compare a herd7 log with the solver"
    )
    compared.add_argument("log", type=Path)
    compared.add_argument(
        "path", type=Path, nargs="*", help="a litmus file or directory"
    )
    chosen = parser.parse_args(arguments)
    if chosen.command == "compare":
        return compare(chosen.log, chosen.path)
    if chosen.command == "export":
        print(f"{herd.write_suite(chosen.directory)} tests in {chosen.directory}")
        return 0
    unknown = [name for name in chosen.test if name not in SUITE]
    if unknown:
        parser.error(f"no such test: {', '.join(unknown)}")
    print(*table(SUITE[name] for name in chosen.test or SUITE), sep="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
