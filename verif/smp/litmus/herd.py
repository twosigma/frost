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

"""Exchange litmus tests and results with herd7.

``write_suite`` writes the base-ISA tests of the suite as files that herd7 reads, and
the solver's results in the format of a herd7 log.  ``compare_log`` checks a herd7 log
against the solver, for the suite or for any directory of litmus tests.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from .program import LitmusError, Program, canonical, parse
from .rvwmo import RULES, Machine, outcomes
from .suite import SUITE

# herd7's RISC-V model covers the RVWMO chapter: FENCE.I orders nothing in it.
HERD_MODEL = Machine(rules=RULES, fetch_fence=False)


@dataclass(frozen=True)
class Result:
    """The final states that a log lists for one test."""

    names: tuple[str, ...]
    states: frozenset[tuple[str, ...]]


def read_log(text: str) -> dict[str, Result]:
    """Return the results of a herd7 log by test name."""
    results: dict[str, Result] = {}
    pattern = re.compile(r"^Test (\S+) \w+\nStates (\d+)\n((?:.*;\s*\n)*)", flags=re.M)
    for match in pattern.finditer(text):
        states = []
        names: tuple[str, ...] = ()
        for line in match[3].splitlines():
            cells = [cell.strip() for cell in line.split(";") if cell.strip()]
            pairs = [cell.partition("=") for cell in cells]
            names = tuple(left.strip("[]") for left, _, _ in pairs)
            states.append(tuple(right for _, _, right in pairs))
        if len(states) != int(match[2]):
            raise LitmusError(f"{match[1]}: {len(states)} of {match[2]} states")
        results[match[1]] = Result(names, frozenset(states))
    return results


def solve(program: Program, names: tuple[str, ...], machine: Machine) -> Result:
    """Return the solver's final states in the notation of a log."""
    addresses = {address: name for name, (address, _) in program.locations.items()}
    states = set()
    filtered = tuple(name for name, _ in program.required)
    wanted = tuple(canonical(name) for name in names)
    for full in outcomes(program, (*wanted, *filtered), machine):
        outcome, limits = full[: len(names)], full[len(names) :]
        if limits != tuple(value for _, value in program.required):
            continue
        cells = []
        for name, value in zip(names, outcome, strict=True):
            size = 4 if ":" in name else program.locations[name][1]
            wide = value in addresses or ":" in name or size == 8
            signed = value - (1 << 64) if wide and value >> 63 else value
            cells.append(addresses.get(value, str(signed)))
        states.add(tuple(cells))
    return Result(names, frozenset(states))


def compare_log(
    results: Mapping[str, Result], sources: Mapping[str, str]
) -> tuple[int, dict[str, str], list[str]]:
    """Compare a log with the solver.

    Returns the number of tests that agree, the tests that could not be read with the
    reason, and one line for each difference.
    """
    agree, unread, differences = 0, {}, []
    for name, expected in results.items():
        if name not in sources:
            unread[name] = "no such test"
            continue
        try:
            found = solve(parse(sources[name]), expected.names, HERD_MODEL)
        except (LitmusError, KeyError) as error:
            unread[name] = f"{type(error).__name__}: {error}"
            continue
        if found.states == expected.states:
            agree += 1
            continue
        for who, states in (
            ("only in the log", expected.states - found.states),
            ("only from the solver", found.states - expected.states),
        ):
            for state in sorted(states):
                text = " ".join(map("=".join, zip(expected.names, state, strict=True)))
                differences.append(f"{name}: {text} {who}")
    return agree, unread, differences


def read_sources(paths: Iterable[Path]) -> dict[str, str]:
    """Return the text of every litmus test below the given paths, by its name."""
    sources: dict[str, str] = {}
    for root in paths:
        for path in sorted(root.rglob("*.litmus")) if root.is_dir() else [root]:
            text = path.read_text(errors="replace")
            match = re.match(r"\s*RISCV\s+(\S+)", text)
            if match is not None:
                sources.setdefault(match[1], text)
    return sources


def write_suite(directory: Path) -> int:
    """Write the base-ISA tests and the solver's log.  Return the number of tests."""
    directory.mkdir(parents=True, exist_ok=True)
    log = []
    tests = [test for test in SUITE.values() if test.program.is_base_isa]
    for test in tests:
        (directory / f"{test.name}.litmus").write_text(test.source)
        result = solve(test.program, test.observed, HERD_MODEL)
        states = sorted(result.states)
        rows = [
            " ".join(f"{name}={value};" for name, value in zip(result.names, state))
            for state in states
        ]
        target = tuple(test.show((value,)) for value in test.target)
        hits = states.count(target)
        observation = (
            "Never" if not hits else "Always" if len(states) == 1 else "Sometimes"
        )
        condition = test.source[test.source.index("exists") :].strip()
        log += [
            f"Test {test.name} Allowed",
            f"States {len(states)}",
            *rows,
            "Ok" if hits else "No",
            "Witnesses",
            f"Positive: {hits} Negative: {len(states) - hits}",
            f"Condition {condition}",
            f"Observation {test.name} {observation} {hits} {len(states) - hits}",
            "",
        ]
    (directory / "solver.log").write_text("\n".join(log))
    return len(tests)
