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

"""Check that a push marked [no-rtl] changes only documentation and host tests.

A push to main whose head commit message contains [no-rtl] runs beside the
other main runs instead of waiting behind them. This check fails the run if
the push changes anything else: RTL, formal files, benches, software, scripts,
fixtures, build files or workflows. Every file is protected unless a rule
below allows it.

GitHub keeps one waiting run per group, so a marked push can replace a marked
run that had not started. The check therefore covers every commit since the
last one without the marker.

Before a landing, run it on the branch:

    python3 tests/ci_landing_guard.py --before origin/main --head HEAD
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

MARKER = "[no-rtl]"
ROOT = Path(__file__).resolve().parents[1]
DOCUMENTATION = ("docs/", "perf-modeling/docs/", "perf-modeling/results/")
HOST_TEST = re.compile(r"tests/(test_\w+)\.py")
# The marks that select a test for a simulation, formal or synthesis job.
JOB_MARK = re.compile(r"\bpytestmark\b|\bmark\.(?:cocotb|formal|synthesis|slow)")
REGULAR_MODES = {"000000", "100644", "100755"}


class GuardError(Exception):
    """The push cannot be checked."""


def git(root: Path, *arguments: str, allowed: tuple[int, ...] = (0,)) -> str:
    """Return the output of a Git command, or raise GuardError."""
    result = subprocess.run(
        ["git", "-C", str(root), *arguments], capture_output=True, text=True
    )
    if result.returncode not in allowed:
        raise GuardError(f"git {arguments[0]} failed: {result.stderr.strip()}")
    return result.stdout


def last_unmarked(root: Path, before: str, head: str) -> str:
    """Return the newest commit without the marker, starting at before.

    before must be an ancestor of head along first parents, as in a push that
    adds commits. GitHub compares the marker without regard to case.
    """
    start = git(root, "rev-parse", "--verify", "--quiet", f"{before}^{{commit}}")
    history = git(root, "rev-list", "--first-parent", head).split()
    if start.strip() not in history:
        raise GuardError(f"{before} is not a first-parent ancestor of {head}")
    for commit in history[history.index(start.strip()) :]:
        if MARKER not in git(root, "log", "-1", "--format=%B", commit).lower():
            return commit
    raise GuardError("no earlier commit is without the marker")


def host_only(root: Path, path: str, base: str, head: str) -> bool:
    """Return whether only the host test job can run a test file.

    No other tracked file may name it, except Markdown, and neither version may
    have a mark that selects it for another job.
    """
    match = HOST_TEST.fullmatch(path)
    if match is None:
        return False
    others = (":(top)", ":(top,exclude)*.md", f":(top,exclude){path}")
    named = git(
        root,
        "grep",
        "-l",
        "-w",
        "-F",
        "-e",
        match[1],
        head,
        "--",
        *others,
        allowed=(0, 1),
    )
    if named:
        return False
    for commit in (base, head):
        if git(root, "ls-tree", commit, "--", path):
            if JOB_MARK.search(git(root, "show", f"{commit}:{path}")):
                return False
    return True


def protected_changes(root: Path, base: str, head: str) -> list[str]:
    """Return the changed files that a marked push may not change."""
    fields = git(root, "diff", "--raw", "--no-renames", "-z", base, head).split("\0")
    protected = []
    for description, path in zip(fields[0:-1:2], fields[1::2], strict=True):
        old_mode, new_mode = description.lstrip(":").split()[:2]
        documentation = path.endswith(".md") or path.startswith(DOCUMENTATION)
        if not {old_mode, new_mode} <= REGULAR_MODES or not (
            documentation or host_only(root, path, base, head)
        ):
            protected.append(path)
    return protected


def main(argv: Iterable[str] | None = None) -> int:
    """Check a push and explain a failure."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--before", required=True, help="main before the push")
    parser.add_argument("--head", required=True, help="the pushed commit")
    parser.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    arguments = parser.parse_args(None if argv is None else list(argv))
    try:
        base = last_unmarked(arguments.root, arguments.before, arguments.head)
        protected = protected_changes(arguments.root, base, arguments.head)
    except GuardError as error:
        print(f"::error::The {MARKER} push cannot be checked: {error}")
        return 1
    if protected:
        print(
            f"::error::This push is marked {MARKER} but changes {len(protected)} "
            f"protected files since {base[:10]}. Push again without the marker."
        )
        print("\n".join(protected))
        return 1
    print(f"No protected file changed since {base[:10]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
