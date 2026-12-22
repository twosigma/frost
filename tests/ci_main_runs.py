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

"""List the runs of the CI workflow, and count the ones that main started.

The Actions cache can drop an entry, or return an older one after a failed
save. Nothing in an entry shows that it is the newest. GitHub's list of runs
shows it: the list has every attempt of a job with its conclusion, even if the
attempt was cancelled or lost its machine. Three decisions use it:

- the count of main runs below, which bounds how long a pass is reused,
- whether the pass of a simulation is its last result (ci_sim_reuse.py),
- whether a push to main started a run (ci_landing_guard.py).

One request returns the newest LISTED runs with every attempt of one job. A
caller that needs a complete list names the first run that it must contain.

Run as a script in the first job of a push to main, this file counts the run.
A block is FULL_RUN_PERIOD counts long. The count continues only if the saved
one is the newest: GitHub lists every run since the block began, and the saved
count knows each of them whose first job ended. Otherwise a count starts at 0,
which ends all reuse. A rerun keeps the count that its run saved.
"""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ci_reuse import FULL_RUN_PERIOD, no_rtl_push, write_output

ROOT = Path(__file__).resolve().parents[1]
# gh replaces the owner and the name of the repository.
WORKFLOW = "https://github.com/{owner}/{repo}/actions/workflows/ci.yml"
LISTED = 100
# GitHub refuses to repeat a run more than 50 times.
ATTEMPTS = 60
QUERY = """
query($url: URI!, $job: String!, $runs: Int!, $attempts: Int!) {
  resource(url: $url) {
    ... on Workflow {
      runs(first: $runs, orderBy: {field: CREATED_AT, direction: DESC}) {
        nodes {
          databaseId
          runNumber
          event
          checkSuite {
            commit { oid message }
            checkRuns(first: $attempts, filterBy: {checkName: $job, checkType: ALL}) {
              totalCount
              nodes { databaseId status conclusion startedAt completedAt }
            }
          }
        }
      }
    }
  }
}
"""

# A push whose head commit message contains this is not counted.
MARKER = "[no-rtl]"
# The job that counts a run, and the directory that CI caches for the count.
COUNTING_JOB = "Select jobs"
COUNT = Path(".ci-main-runs/count")
ENTRY = "main-run-count-"
COUNT_FIELDS = {"blocks", "count", "ended", "lifetime", "run"}


class RunListError(Exception):
    """GitHub did not list the runs."""


@dataclasses.dataclass(frozen=True)
class Attempt:
    """One execution of a job, with GitHub's own times.

    A rerun of other jobs lists this one again under another id, with its old
    times and conclusion.
    """

    id: int
    status: str
    conclusion: str | None
    started: str
    completed: str | None

    @property
    def waiting(self) -> bool:
        """Return whether no machine has started the job."""
        return self.status not in ("IN_PROGRESS", "COMPLETED")

    @property
    def passed(self) -> bool:
        """Return whether the whole job ended with success."""
        return self.status == "COMPLETED" and self.conclusion == "SUCCESS"


@dataclasses.dataclass(frozen=True)
class Run:
    """One run of the CI workflow and the attempts of the job asked for."""

    id: int
    number: int
    # The workflow starts for a push to no other branch than main.
    push: bool
    commit: str
    marked: bool
    attempts: tuple[Attempt, ...]


def parse_run(node: Mapping[str, Any]) -> Run:
    """Read a run from GitHub's answer."""
    suite = node["checkSuite"]
    listed = suite["checkRuns"]
    if listed["totalCount"] != len(listed["nodes"]):
        raise ValueError(f"run {node['runNumber']} has more attempts than listed")
    return Run(
        id=int(node["databaseId"]),
        number=int(node["runNumber"]),
        push=node["event"] == "push",
        commit=str(suite["commit"]["oid"]),
        marked=MARKER in suite["commit"]["message"].lower(),
        attempts=tuple(
            Attempt(
                id=int(attempt["databaseId"]),
                status=str(attempt["status"]),
                conclusion=attempt["conclusion"],
                started=attempt["startedAt"] or "",
                completed=attempt["completedAt"],
            )
            for attempt in listed["nodes"]
        ),
    )


def workflow_runs(job: str, root: Path = ROOT) -> dict[int, Run]:
    """Return the newest runs by their number, with every attempt of a job.

    The job is named as GitHub shows it, with the values of its matrix row.
    """
    fields = {
        "-F": (f"url={WORKFLOW}", f"runs={LISTED}", f"attempts={ATTEMPTS}"),
        "-f": (f"job={job}", f"query={QUERY}"),
    }
    options = [
        item for flag, values in fields.items() for v in values for item in (flag, v)
    ]
    try:
        result = subprocess.run(
            ["gh", "api", "graphql", *options],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode:
            raise ValueError(result.stderr.strip() or "gh failed")
        nodes = json.loads(result.stdout)["data"]["resource"]["runs"]["nodes"]
        runs = [parse_run(node) for node in nodes]
    except (
        OSError,
        ValueError,
        LookupError,
        TypeError,
        AttributeError,
        subprocess.SubprocessError,
    ) as error:
        raise RunListError(f"GitHub does not list the CI runs: {error}") from error
    if not runs or len({run.number for run in runs}) != len(runs):
        raise RunListError("GitHub lists no CI runs, or one of them twice")
    return {run.number: run for run in runs}


def covers(runs: Mapping[int, Run], first: int) -> bool:
    """Return whether a list has every run from the first one to the newest.

    Run numbers have no gaps, so a missing one is a run that was deleted or
    that is older than the list.
    """
    return bool(runs) and set(range(first, max(runs) + 1)) <= runs.keys()


# ---------------------------------------------------------------------------
# The count of main runs
# ---------------------------------------------------------------------------


def read_count(path: Path, matched: str) -> dict[str, Any] | None:
    """Return the count that CI restored, or None.

    CI passes the name of the restored entry, which is empty after a failed
    restore. A file can exist then too.
    """
    try:
        saved = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if (
        not isinstance(saved, dict)
        or saved.keys() != COUNT_FIELDS
        or matched != f"{ENTRY}{saved['run']}"
        or type(saved["count"]) is not int
        or not isinstance(saved["lifetime"], str)
        or not all(
            isinstance(saved[name], list)
            and saved[name]
            and all(type(number) is int for number in saved[name])
            for name in ("blocks", "ended")
        )
    ):
        return None
    return saved


def counted(runs: Mapping[int, Run]) -> set[int]:
    """Return the runs that may have saved a count: their first job ended."""
    return {
        run.number
        for run in runs.values()
        if run.push
        and not run.marked
        and any(attempt.status == "COMPLETED" for attempt in run.attempts)
    }


def block_start(saved: Mapping[str, Any], marked: bool) -> int:
    """Return the number of the run that began the block of a run's passes.

    A marked run has the count of the newest counted run. If that count begins
    a block, its run may be simulating everything, so the marked run uses
    the block before. It does so until the next counted run.
    """
    begins = saved["count"] and saved["count"] % FULL_RUN_PERIOD == 0
    start: int = saved["blocks"][0 if marked and begins else -1]
    return start


def interruption(
    saved: Mapping[str, Any], runs: Mapping[int, Run], number: int, marked: bool
) -> str:
    """Return why a saved count may not be the newest, or nothing.

    The numbers of two runs do not tell which one counted first, because a
    waiting run or a rerun can start after a newer run ended. No run uses a
    block that a newer run began, so a list that starts at the block's first
    run has every run with the block's passes.
    """
    first = block_start(saved, marked)
    if number < first:
        return f"run {first}, which began the block, is newer than this run"
    if not covers(runs, first):
        return f"GitHub does not list every run since {first}, which began the block"
    if missing := counted(runs) - {*saved["ended"], number}:
        return f"it does not know run {min(missing)}"
    return ""


def next_count(
    saved: Mapping[str, Any] | None, runs: Mapping[int, Run], run: str, number: int
) -> dict[str, Any]:
    """Return the count of a run that is not marked."""
    ended = sorted({*counted(runs), number})
    if saved is None:
        # The first run of a count names it.
        return {
            "count": 0,
            "lifetime": run,
            "run": run,
            "blocks": [number],
            "ended": ended,
        }
    count = saved["count"] + 1
    blocks = saved["blocks"]
    if count % FULL_RUN_PERIOD == 0:
        blocks = [blocks[-1], number]
    return {**saved, "count": count, "run": run, "blocks": blocks, "ended": ended}


def main() -> int:
    """Count this run and print what it can reuse."""
    run = os.environ["GITHUB_RUN_ID"]
    number = int(os.environ["GITHUB_RUN_NUMBER"])
    marked = no_rtl_push()
    saved = read_count(COUNT, os.environ["MATCHED"])
    if saved is None or saved["run"] != run:
        runs = workflow_runs(COUNTING_JOB)
        if saved and (reason := interruption(saved, runs, number, marked)):
            print(f"The count is not the newest: {reason}")
            saved = None
        if not marked:
            saved = next_count(saved, runs, run, number)
    if saved is None:
        print("There is no count to read, so this run reuses nothing")
        return 0
    if not marked:
        COUNT.parent.mkdir(exist_ok=True)
        COUNT.write_text(json.dumps(saved) + "\n")
    write_output("main_run", str(saved["count"]))
    write_output("main_lifetime", saved["lifetime"])
    write_output("main_block", str(block_start(saved, marked)))
    print(f"Main run {saved['count']} of the count started by run {saved['lifetime']}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RunListError as error:
        sys.exit(f"The run cannot be counted: {error}")
