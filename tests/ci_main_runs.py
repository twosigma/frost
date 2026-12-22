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
from datetime import datetime
from decimal import Decimal
import json
import os
import re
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
# Stay well below the 2-minute sim-reuse step budget so a slow query falls
# back cleanly to simulating instead of timing out the step.
QUERY_TIMEOUT = 45
# Recognized GitHub GraphQL CheckStatusState and CheckConclusionState values.
WAITING_STATUSES = frozenset({"QUEUED", "WAITING", "PENDING", "REQUESTED"})
ACTIVE_STATUSES = frozenset({"IN_PROGRESS"})
COMPLETED_STATUSES = frozenset({"COMPLETED"})
VALID_STATUSES = WAITING_STATUSES | ACTIVE_STATUSES | COMPLETED_STATUSES
VALID_CONCLUSIONS = frozenset(
    {
        "ACTION_REQUIRED",
        "CANCELLED",
        "FAILURE",
        "NEUTRAL",
        "SKIPPED",
        "STALE",
        "STARTUP_FAILURE",
        "SUCCESS",
        "TIMED_OUT",
    }
)
TIMESTAMP = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9])"
    r"(?:\.([0-9]+))?Z"
)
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

    def __post_init__(self) -> None:
        """Fail closed if an unrecognized status is constructed."""
        if self.status not in VALID_STATUSES:
            raise ValueError(f"unrecognized attempt status: {self.status!r}")

    @property
    def waiting(self) -> bool:
        """Return whether no machine has started the job."""
        return self.status in WAITING_STATUSES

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


def parse_timestamp(value: Any) -> tuple[datetime, Decimal]:
    """Parse an ISO-8601 UTC timestamp into an exact chronological key.

    Separates whole seconds (validated by datetime.fromisoformat) from any
    fractional seconds (as exact Decimal) so comparisons never suffer from
    string-order mismatches between '.' and 'Z' or sub-microsecond truncation.
    """
    if not isinstance(value, str):
        raise ValueError(f"invalid timestamp: {value!r}")
    match = TIMESTAMP.fullmatch(value)
    if match is None:
        raise ValueError(f"invalid timestamp: {value!r}")
    whole = datetime.fromisoformat(match.group(1) + "+00:00")
    fraction = Decimal(f"0.{match.group(2)}") if match.group(2) else Decimal(0)
    return whole, fraction


def valid_timestamp(value: Any) -> bool:
    """Return whether a value is a well-formed ISO-8601 UTC timestamp."""
    try:
        parse_timestamp(value)
    except ValueError:
        return False
    return True


def _positive_int(value: Any, name: str) -> int:
    """Require a strictly positive integer (excluding booleans)."""
    if type(value) is not int or value <= 0:
        raise ValueError(f"invalid {name}: {value!r}")
    return value


def validate_attempt(attempt: Attempt) -> str:
    """Return an error reason if an Attempt has invalid status/conclusion/times."""
    if attempt.status not in VALID_STATUSES:
        return "GitHub lists an unrecognized job status"
    if attempt.status == "COMPLETED":
        if attempt.conclusion not in VALID_CONCLUSIONS:
            return "GitHub lists an unrecognized job conclusion"
        if not attempt.started or attempt.completed is None:
            return "GitHub lists an invalid job timestamp"
        try:
            started_ts = parse_timestamp(attempt.started)
            completed_ts = parse_timestamp(attempt.completed)
        except ValueError:
            return "GitHub lists an invalid job timestamp"
        if completed_ts < started_ts:
            return "GitHub lists a job that ended before it started"
        return ""
    if attempt.conclusion is not None or attempt.completed is not None:
        return "GitHub lists an invalid incomplete job attempt"
    if attempt.status == "IN_PROGRESS":
        if not attempt.started or not valid_timestamp(attempt.started):
            return "GitHub lists an invalid job timestamp"
    elif attempt.started and not valid_timestamp(attempt.started):
        return "GitHub lists an invalid job timestamp"
    return ""


def parse_attempt(item: Any) -> Attempt:
    """Read and validate one check-run attempt from GitHub's GraphQL answer."""
    if not isinstance(item, Mapping):
        raise ValueError("attempt entry is not an object")
    attempt_id = _positive_int(item["databaseId"], "attempt databaseId")
    status = item["status"]
    if not isinstance(status, str) or status not in VALID_STATUSES:
        raise ValueError(f"unrecognized attempt status: {status!r}")
    conclusion = item["conclusion"]
    started = item["startedAt"]
    completed = item["completedAt"]
    if status == "COMPLETED":
        if not isinstance(conclusion, str) or conclusion not in VALID_CONCLUSIONS:
            raise ValueError(f"invalid completed conclusion: {conclusion!r}")
        try:
            started_ts = parse_timestamp(started)
            completed_ts = parse_timestamp(completed)
        except ValueError as error:
            raise ValueError(
                f"completed attempt {attempt_id} lacks valid timestamps"
            ) from error
        if completed_ts < started_ts:
            raise ValueError(f"completed attempt {attempt_id} ended before it started")
    else:
        if conclusion is not None or completed is not None:
            raise ValueError(
                f"non-completed attempt {attempt_id} has conclusion or completedAt"
            )
        if status == "IN_PROGRESS":
            if not valid_timestamp(started):
                raise ValueError(
                    f"in-progress attempt {attempt_id} lacks valid startedAt"
                )
        elif started is not None and not valid_timestamp(started):
            raise ValueError(f"waiting attempt {attempt_id} has invalid startedAt")
    return Attempt(
        id=attempt_id,
        status=status,
        conclusion=conclusion,
        started=started or "",
        completed=completed,
    )


def parse_run(node: Mapping[str, Any]) -> Run:
    """Read a run from GitHub's answer, validating identity and attempts."""
    if not isinstance(node, Mapping):
        raise ValueError("run entry is not an object")
    run_id = _positive_int(node["databaseId"], "run databaseId")
    run_number = _positive_int(node["runNumber"], "runNumber")
    event = node["event"]
    if not isinstance(event, str) or not event:
        raise ValueError(f"run {run_number} lacks a valid event")
    suite = node["checkSuite"]
    if not isinstance(suite, Mapping):
        raise ValueError(f"run {run_number} lacks checkSuite")
    commit = suite["commit"]
    if not isinstance(commit, Mapping):
        raise ValueError(f"run {run_number} lacks commit")
    oid = commit["oid"]
    message = commit["message"]
    if not isinstance(oid, str) or not oid or not isinstance(message, str):
        raise ValueError(f"run {run_number} lacks valid commit metadata")
    listed = suite["checkRuns"]
    if not isinstance(listed, Mapping):
        raise ValueError(f"run {run_number} lacks checkRuns")
    total = listed["totalCount"]
    items = listed["nodes"]
    if type(total) is not int or not isinstance(items, list) or total != len(items):
        raise ValueError(f"run {run_number} has more attempts than listed")
    attempts = tuple(parse_attempt(item) for item in items)
    if len({attempt.id for attempt in attempts}) != len(attempts):
        raise ValueError(f"run {run_number} lists an attempt ID more than once")
    return Run(
        id=run_id,
        number=run_number,
        push=event == "push",
        commit=oid,
        marked=MARKER in message.lower(),
        attempts=attempts,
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
            timeout=QUERY_TIMEOUT,
        )
        if result.returncode:
            raise ValueError(result.stderr.strip() or "gh failed")
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict):
            raise ValueError("unexpected GraphQL response")
        if "errors" in payload and payload["errors"] not in (None, []):
            raise ValueError(f"GraphQL errors: {payload['errors']}")
        nodes = payload["data"]["resource"]["runs"]["nodes"]
        if not isinstance(nodes, list):
            raise ValueError("missing runs list")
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
    if len({run.id for run in runs}) != len(runs):
        raise RunListError("GitHub lists a CI run ID more than once")
    attempt_ids = [attempt.id for run in runs for attempt in run.attempts]
    if len(set(attempt_ids)) != len(attempt_ids):
        raise RunListError("GitHub lists a job attempt more than once")
    return {run.number: run for run in runs}


def covers(runs: Mapping[int, Run], first: int, last: int | None = None) -> bool:
    """Return whether a list has every run from first through last (or the newest).

    Run numbers have no gaps, so a missing one is a run that was deleted, is
    older than the list, or has not appeared in it yet.
    """
    if not runs:
        return False
    end = max(runs) if last is None else max(max(runs), last)
    return first <= end and set(range(first, end + 1)) <= runs.keys()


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
    run has every run with the block's passes. A rerun whose exact count entry
    was evicted must not advance a newer count.
    """
    first = block_start(saved, marked)
    if number not in runs:
        return f"GitHub does not list run {number}"
    if number < first:
        return f"run {first}, which began the block, is newer than this run"
    if not covers(runs, first, number):
        return f"GitHub does not list every run since {first}, which began the block"
    if not marked and (number in saved["ended"] or number in counted(runs)):
        return f"run {number} was already counted"
    if missing := counted(runs) - set(saved["ended"]):
        return f"it does not know run {min(missing)}"
    return ""


def next_count(
    saved: Mapping[str, Any] | None, runs: Mapping[int, Run], run: str, number: int
) -> dict[str, Any]:
    """Return the count of a run that is not marked."""
    if saved is not None and interruption(saved, runs, number, False):
        saved = None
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
        if number not in runs:
            raise RunListError(f"GitHub does not list run {number}")
        if run.isdigit() and runs[number].id != int(run):
            raise RunListError(f"GitHub lists another ID for run {number}")
        if not marked and (
            number in counted(runs)
            or (saved is not None and number in saved["ended"])
            or os.environ.get("GITHUB_RUN_ATTEMPT", "1") != "1"
        ):
            raise RunListError(f"the saved count for rerun {number} is missing")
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
