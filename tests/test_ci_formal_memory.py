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

"""Tests for the CI memory record writer and the fixture import script.

The live burst check requires cgroup-v2 ``memory.peak``. A temporary file
fixture exercises that prerequisite independently of the container's cgroup.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import ci_formal
import ci_formal_memory
from ci_matrix import workflow_jobs
import ci_parallel
import ci_parallel_worker
import import_formal_memory

TASK_A = "tests/test_x.py::test_a[one]"
TASK_B = "tests/test_x.py::test_a[two]"


def _record(
    task: str,
    peak: int,
    method: str = ci_formal_memory.METHOD_CGROUP,
    exact: bool = True,
    upper: int | None = None,
) -> dict[str, Any]:
    return ci_formal_memory.make_record(
        task,
        peak,
        1.5,
        method,
        samples=3,
        max_overlap=1,
        exact=exact,
        upper_bound_bytes=upper,
    )


def _fixtures(tmp_path: Path, records: dict[str, dict[str, Any]]) -> Path:
    directory = tmp_path / "fixtures"
    (directory / "measurements" / "test_x").mkdir(parents=True)
    for index, (task, record) in enumerate(records.items()):
        path = directory / "measurements" / "test_x" / f"t{index}.json"
        path.write_text(json.dumps({task: record}, indent=2) + "\n")
    return directory


def _read(directory: Path, name: str) -> dict[str, Any]:
    return json.loads((directory / "measurements" / "test_x" / name).read_text())


def test_make_and_load_records_round_trip(tmp_path: Path) -> None:
    """A written record keeps the task, peak, wall time and method."""
    path = tmp_path / "out" / "records.jsonl"
    ci_formal_memory.append_record(path, _record(TASK_A, 123_456_789))
    ci_formal_memory.append_record(
        path,
        ci_formal_memory.make_record(
            TASK_B, 5, 2.0, ci_formal_memory.METHOD_RSS, samples=1, max_overlap=2
        ),
    )
    loaded = ci_formal_memory.load_records(path)
    assert [r["task"] for r in loaded] == [TASK_A, TASK_B]
    assert loaded[0]["peak_bytes"] == 123_456_789
    assert loaded[0]["seconds"] == 1.5
    assert loaded[0]["method"] == ci_formal_memory.METHOD_CGROUP
    assert loaded[1]["max_overlap"] == 2


def test_append_record_is_atomic_across_threads(tmp_path: Path) -> None:
    """Concurrent workers never interleave partial lines."""
    path = tmp_path / "records.jsonl"

    def write(worker: int) -> None:
        for step in range(25):
            ci_formal_memory.append_record(
                path, _record(f"t::{worker}[{step}]", 1000 + step)
            )

    threads = [threading.Thread(target=write, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(ci_formal_memory.load_records(path)) == 100


@pytest.mark.parametrize(
    "line",
    [
        "not json",
        json.dumps({"task": TASK_A, "peak_bytes": 0, "method": "m"}),
        json.dumps({"task": TASK_A, "peak_bytes": True, "method": "m"}),
        json.dumps({"task": TASK_A, "peak_bytes": "9", "method": "m"}),
        json.dumps({"peak_bytes": 9, "method": "m"}),
        json.dumps({"task": TASK_A, "peak_bytes": 9}),
    ],
)
def test_load_records_rejects_malformed_lines(tmp_path: Path, line: str) -> None:
    """Corrupt or incomplete lines fail loudly instead of importing garbage."""
    path = tmp_path / "bad.jsonl"
    path.write_text(line + "\n")
    with pytest.raises(ValueError):
        ci_formal_memory.load_records(path)


@pytest.mark.parametrize("max_overlap", [None, "2", 2.0, True, False, 0, -1])
def test_load_records_rejects_invalid_max_overlap(
    tmp_path: Path, max_overlap: object
) -> None:
    """Reject malformed overlap counts with the offending line's location."""
    path = tmp_path / "records.jsonl"
    ci_formal_memory.append_record(path, _record(TASK_A, 100))
    ci_formal_memory.append_record(
        path, {**_record(TASK_B, 200), "max_overlap": max_overlap}
    )
    with pytest.raises(ValueError) as error:
        ci_formal_memory.load_records(path)
    assert str(error.value) == f"{path}:2: max_overlap must be a positive integer"


def test_legacy_record_without_max_overlap_is_importable(tmp_path: Path) -> None:
    """Preserve legacy records and import their peaks with the solo default."""
    path = tmp_path / "legacy.jsonl"
    record = _record(TASK_A, 100)
    del record["max_overlap"]
    ci_formal_memory.append_record(path, record)
    assert ci_formal_memory.load_records(path) == [record]
    assert import_formal_memory.collect_peaks([path], margin=1.0) == (
        {TASK_A: 100},
        [],
        [],
    )


def test_parallel_runner_writes_a_record_per_passed_task(tmp_path: Path) -> None:
    """--memory-records keeps one worker on the measuring path and records passes only."""
    suite = tmp_path / "test_rec.py"
    suite.write_text(
        "import pytest\n\n"
        "@pytest.mark.parametrize('case', ['ok', 'bad', 'skipme'])\n"
        "def test_case(case: str) -> None:\n"
        "    if case == 'bad':\n"
        "        assert False\n"
        "    if case == 'skipme':\n"
        "        pytest.skip('reused')\n"
    )
    records = tmp_path / "records.jsonl"
    rc = ci_parallel.main(
        [
            "formal",
            "--workers",
            "1",
            "--memory-records",
            str(records),
            "--",
            "pytest",
            str(suite),
        ]
    )
    assert rc == 1
    loaded = ci_formal_memory.load_records(records)
    assert [r["task"].rsplit("[", 1)[1] for r in loaded] == ["ok]"]
    assert loaded[0]["peak_bytes"] > 0
    assert loaded[0]["max_overlap"] == 1
    assert loaded[0]["method"] in (
        ci_formal_memory.METHOD_CGROUP,
        ci_formal_memory.METHOD_RSS,
    )


def test_parallel_runner_records_overlap_with_short_failure(tmp_path: Path) -> None:
    """A short failure affects a concurrent pass and emits no memory record."""
    suite = tmp_path / "test_overlap.py"
    suite.write_text(
        """\
import os
import time
from pathlib import Path

import pytest


def wait_until(ready, message):
    deadline = time.monotonic() + 60
    while not ready():
        if time.monotonic() >= deadline:
            pytest.fail(message, pytrace=False)
        time.sleep(0.01)


def test_survivor():
    queue = Path(os.environ['FROST_PARALLEL_QUEUE_DIR'])
    (queue / 'survivor-ready').touch()
    # The sibling reports its result only after releasing its slot.
    results = queue / 'results.jsonl'
    wait_until(lambda: results.stat().st_size > 0, 'sibling did not report its failure')


def test_short_failure():
    queue = Path(os.environ['FROST_PARALLEL_QUEUE_DIR'])
    wait_until((queue / 'survivor-ready').exists, 'survivor did not start')
    pytest.fail('injected short failure', pytrace=False)
"""
    )
    records = tmp_path / "records.jsonl"
    report = tmp_path / "queue-report.json"
    rc = ci_parallel.main(
        [
            "formal",
            "--workers",
            "2",
            "--memory-budget-bytes",
            "0",
            "--memory-records",
            str(records),
            "--report-json",
            str(report),
            "--",
            "pytest",
            "--rootdir",
            str(tmp_path),
            str(suite),
        ]
    )
    assert rc == 1
    data = json.loads(report.read_text())
    survivor = f"{suite.name}::test_survivor"
    sibling = f"{suite.name}::test_short_failure"
    assert data["missing"] == []
    assert data["max_concurrent_workers"] == 2
    tasks = {task["nodeid"]: task for task in data["tasks"]}
    assert {nodeid: task["outcome"] for nodeid, task in tasks.items()} == {
        survivor: "passed",
        sibling: "failed",
    }
    assert "injected short failure" in tasks[sibling]["error"]
    (record,) = ci_formal_memory.load_records(records)
    assert record["task"] == survivor
    assert record["max_overlap"] == 2
    assert record["exact"] is False
    assert record["method"] == ci_formal_memory.METHOD_RSS
    assert import_formal_memory.collect_peaks([records]) == ({}, [], [survivor])


@pytest.mark.parametrize("timed_out", [False, True], ids=["failed", "timed-out"])
def test_short_unsuccessful_sibling_makes_survivor_non_exact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timed_out: bool
) -> None:
    """A sibling that fails between the survivor's samples still counts as overlap."""
    records = tmp_path / "records.jsonl"
    monkeypatch.setenv(ci_formal_memory.RECORDS_ENV, str(records))
    nodes = [TASK_A, TASK_B]
    (tmp_path / "queue.json").write_text(json.dumps(nodes))
    (tmp_path / "nodes.json").write_text(json.dumps(nodes))
    survivor = ci_parallel_worker._ParallelWorkerPlugin(tmp_path, "0")
    sibling = ci_parallel_worker._ParallelWorkerPlugin(tmp_path, "1")

    container_peak = 100
    monkeypatch.setattr(
        ci_parallel_worker, "_read_cgroup_peak_bytes", lambda: container_peak
    )
    monkeypatch.setattr(ci_parallel_worker, "_read_cgroup_current_bytes", lambda: 100)
    monkeypatch.setattr(ci_parallel_worker, "_process_tree_rss_bytes", lambda _pid: 100)
    # Keep only the entry and exit samples, regardless of how fast the test runs.
    monkeypatch.setattr(
        ci_parallel_worker._TaskMemorySampler, "_run", lambda _self: None
    )

    def run_sibling(**_kwargs: Any) -> None:
        nonlocal container_peak
        container_peak = 300
        if timed_out:
            raise subprocess.TimeoutExpired("formal", timeout=1)
        sibling.pytest_runtest_logreport(
            SimpleNamespace(nodeid=TASK_B, failed=True, when="call", longrepr="failed")
        )

    def session() -> SimpleNamespace:
        # Both workers collect the same tests, then claim their own queue slots.
        return SimpleNamespace(
            items=[
                SimpleNamespace(
                    nodeid=nodeid,
                    ihook=SimpleNamespace(pytest_runtest_protocol=protocol),
                )
                for nodeid, protocol in (
                    (TASK_A, run_survivor),
                    (TASK_B, run_sibling),
                )
            ],
            config=SimpleNamespace(option=SimpleNamespace(collectonly=False)),
            testsfailed=0,
            shouldfail=False,
            shouldstop=False,
        )

    def run_survivor(**_kwargs: Any) -> None:
        sibling_session = session()
        if timed_out:
            with pytest.raises(subprocess.TimeoutExpired):
                sibling.pytest_runtestloop(sibling_session)
        else:
            assert sibling.pytest_runtestloop(sibling_session)

    assert survivor.pytest_runtestloop(session())
    (record,) = ci_formal_memory.load_records(records)
    assert record["task"] == TASK_A
    assert record["samples"] == 2
    assert record["max_overlap"] == 2
    assert record["exact"] is False
    assert record["method"] == ci_formal_memory.METHOD_RSS
    assert record["peak_bytes"] == 100
    assert record["upper_bound_bytes"] == 300
    assert import_formal_memory.collect_peaks([records]) == ({}, [], [TASK_A])


def test_import_adds_memory_and_source(tmp_path: Path) -> None:
    """A task without a peak gets the value, a source label and keeps key order."""
    directory = _fixtures(tmp_path, {TASK_A: {"seconds": 3.0, "source": "s"}})
    summary = import_formal_memory.merge({TASK_A: 1500}, directory, source="ci-77")
    assert summary.added == [TASK_A]
    record = _read(directory, "t0.json")[TASK_A]
    assert record["memory_peak_bytes"] == 1500
    assert record["memory_source"] == "ci-77"
    assert list(record) == ["seconds", "source", "memory_peak_bytes", "memory_source"]
    # The importer's output is what the scheduler reads.
    assert ci_formal.recorded_memory_peak_bytes(record) == 1500


def test_collect_peaks_prefers_exact_then_upper_bound_and_skips_samples(
    tmp_path: Path,
) -> None:
    """Take the largest exact peak or bound across runs and gate sampled-only tasks."""
    path = tmp_path / "r.jsonl"
    add = ci_formal_memory.append_record
    add(path, _record(TASK_A, 1000))
    add(path, _record(TASK_A, 1200))
    add(path, _record(TASK_B, 300, exact=False, upper=900))
    add(path, _record("t::sampled", 500, exact=False))
    peaks, uncertified, _ = import_formal_memory.collect_peaks([path], margin=1.0)
    assert peaks == {TASK_A: 1200, TASK_B: 900}
    assert uncertified == ["t::sampled"]
    peaks, _, _ = import_formal_memory.collect_peaks([path])
    assert peaks[TASK_A] == 1320 and peaks[TASK_B] == 990
    peaks, uncertified, _ = import_formal_memory.collect_peaks(
        [path], accept_sampled=True
    )
    assert peaks["t::sampled"] == 550 and uncertified == []


def test_collect_peaks_skips_containers_that_ever_overlapped_unless_accepted(
    tmp_path: Path,
) -> None:
    """An overlapped record excludes even earlier exact peaks and later solo bounds."""
    add = ci_formal_memory.append_record
    make = ci_formal_memory.make_record
    cgroup = ci_formal_memory.METHOD_CGROUP
    path = tmp_path / "overlapped.jsonl"
    add(path, _record("t::first", 200))
    # Two tasks overlap (combined container peak 900); a third later runs alone
    # (its own peak is 100) but its record carries the same lifetime bound.
    add(
        path,
        make(TASK_A, 400, 1.0, cgroup, samples=3, max_overlap=2, upper_bound_bytes=900),
    )
    add(
        path,
        make(TASK_B, 500, 1.0, cgroup, samples=3, max_overlap=2, upper_bound_bytes=900),
    )
    add(
        path,
        make(
            "t::solo", 100, 1.0, cgroup, samples=3, max_overlap=1, upper_bound_bytes=900
        ),
    )
    clean = tmp_path / "clean.jsonl"
    add(clean, _record("t::other", 100))
    collect = import_formal_memory.collect_peaks
    peaks, uncertified, skipped = collect([path, clean], margin=1.0)
    assert peaks == {"t::other": 100} and uncertified == []
    assert skipped == sorted([TASK_A, TASK_B, "t::first", "t::solo"])
    peaks, _, skipped = collect([path, clean], margin=1.0, accept_overlapped=True)
    assert peaks == {
        TASK_A: 900,
        TASK_B: 900,
        "t::first": 200,
        "t::solo": 900,
        "t::other": 100,
    }
    assert skipped == []
    # A task with a usable record in another container is not reported as skipped.
    add(clean, _record(TASK_A, 200))
    peaks, _, skipped = collect([path, clean], margin=1.0)
    assert peaks[TASK_A] == 200 and TASK_A not in skipped


def test_collect_peaks_never_drops_a_larger_run(tmp_path: Path) -> None:
    """One run's bound does not bound another run; the result covers all runs."""
    add = ci_formal_memory.append_record
    mb = 1_000_000
    two_bounds = tmp_path / "a.jsonl"
    add(two_bounds, _record(TASK_A, 80 * mb, exact=False, upper=100 * mb))
    add(two_bounds, _record(TASK_A, 800 * mb, exact=False, upper=1000 * mb))
    exact_then_big = tmp_path / "b.jsonl"
    add(exact_then_big, _record(TASK_A, 100 * mb))
    add(exact_then_big, _record(TASK_A, 800 * mb, exact=False, upper=1000 * mb))
    exact_and_sample = tmp_path / "c.jsonl"
    add(exact_and_sample, _record(TASK_A, 100 * mb))
    add(exact_and_sample, _record(TASK_A, 700 * mb, exact=False))
    collect = import_formal_memory.collect_peaks
    assert collect([two_bounds], margin=1.0)[0][TASK_A] == 1000 * mb
    assert collect([exact_then_big], margin=1.0)[0][TASK_A] == 1000 * mb
    # A larger plain sample beside an exact run is never dropped.
    assert collect([exact_and_sample], margin=1.0)[0][TASK_A] == 700 * mb
    # A bound is never below its own sample.
    odd = tmp_path / "d.jsonl"
    add(odd, _record(TASK_B, 900, exact=False, upper=500))
    assert collect([odd], margin=1.0)[0][TASK_B] == 900


def test_choose_peak_marks_only_a_rising_container_peak_exact() -> None:
    """Serial tasks that raise the container peak are exact; everything else is sampled."""
    choose = ci_formal_memory.choose_peak
    cg, rss = ci_formal_memory.METHOD_CGROUP, ci_formal_memory.METHOD_RSS
    assert choose(500, 900, 800, 800, 1) == (900, cg, False)
    assert choose(500, 900, 800, 950, 1) == (950, cg, True)
    assert choose(500, 900, 1000, 1000, 1) == (900, cg, False)
    assert choose(500, 900, None, None, 1) == (900, cg, False)
    assert choose(500, 900, 800, 950, 2) == (500, rss, False)
    assert choose(500, None, None, None, 1) == (500, rss, False)
    assert choose(None, None, None, None, 1) is None


def _require_cgroup_peak() -> None:
    if ci_parallel_worker._read_cgroup_peak_bytes() is None:
        pytest.skip("no cgroup v2 memory.peak")


@pytest.mark.parametrize("peak_bytes", [4096, None], ids=["present", "missing"])
def test_burst_cgroup_peak_prerequisite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, peak_bytes: int | None
) -> None:
    """A recorded high-water mark enables the burst check, and absence skips it."""

    def fixture_path(filename: str) -> Path:
        return tmp_path / Path(filename).relative_to("/sys/fs/cgroup")

    monkeypatch.setattr(ci_parallel_worker, "Path", fixture_path)
    if peak_bytes is None:
        with pytest.raises(pytest.skip.Exception, match=r"^no cgroup v2 memory\.peak$"):
            _require_cgroup_peak()
    else:
        (tmp_path / "memory.peak").write_text(f"{peak_bytes}\n", encoding="utf-8")
        assert ci_parallel_worker._read_cgroup_peak_bytes() == peak_bytes
        _require_cgroup_peak()


def test_burst_after_a_larger_task_is_bounded_not_understated(
    tmp_path: Path,
) -> None:
    """A short spike below an earlier high-water mark gets a sound container bound."""
    _require_cgroup_peak()
    suite = tmp_path / "test_burst.py"
    suite.write_text(
        "import time\n\n"
        "def test_a_warm():\n"
        "    x = bytearray(384 << 20)\n"
        "    x[::4096] = b'1' * len(x[::4096])\n"
        "    time.sleep(0.6)\n\n"
        "def test_b_burst():\n"
        "    time.sleep(0.5)\n"
        "    x = bytearray(128 << 20)\n"
        "    x[::4096] = b'1' * len(x[::4096])\n"
        "    del x\n"
        "    time.sleep(0.5)\n"
    )
    records = tmp_path / "records.jsonl"
    rc = ci_parallel.main(
        [
            "formal",
            "--workers",
            "1",
            "--memory-records",
            str(records),
            "--",
            "pytest",
            str(suite),
        ]
    )
    assert rc == 0
    by_name = {
        r["task"].rsplit("::", 1)[1]: r for r in ci_formal_memory.load_records(records)
    }
    burst = by_name["test_b_burst"]
    assert burst["exact"] is False  # the container peak did not rise
    peaks, _, _ = import_formal_memory.collect_peaks([records], margin=1.0)
    task = next(t for t in peaks if t.endswith("test_b_burst"))
    assert peaks[task] >= 128 << 20  # never below the burst itself
    assert peaks[task] >= burst["peak_bytes"]


def test_formal_single_worker_recording_keeps_collection_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--memory-records at one worker dispatches in collection order, not by duration."""
    suite = tmp_path / "test_order.py"
    suite.write_text(
        "import pytest\n\n"
        "@pytest.mark.parametrize('case', ['a', 'b', 'c', 'd'])\n"
        "def test_case(case):\n"
        "    pass\n"
    )
    _, collected, _ = ci_parallel._collect_pytest_nodes(
        [str(suite)], dict(ci_parallel.os.environ)
    )
    monkeypatch.setattr(
        ci_parallel,
        "_formal_duration_estimates",
        lambda: {n: float(i) for i, n in enumerate(collected)},  # reverses order
    )
    records = tmp_path / "records.jsonl"
    rc = ci_parallel.main(
        [
            "formal",
            "--workers",
            "1",
            "--memory-records",
            str(records),
            "--report-json",
            str(tmp_path / "formal-queue.json"),
            "--",
            "pytest",
            str(suite),
        ]
    )
    assert rc == 0
    got = [r["task"] for r in ci_formal_memory.load_records(records)]
    assert got == collected
    report = json.loads((tmp_path / "formal-queue.json").read_text())
    assert [r["nodeid"] for r in report["tasks"] if r["outcome"] == "passed"] == got


def test_import_never_lowers_unless_asked(tmp_path: Path) -> None:
    """A lower new peak leaves the record alone; --allow-lower replaces it."""
    existing = {"seconds": 3.0, "source": "s", "memory_peak_bytes": 5000}
    directory = _fixtures(tmp_path, {TASK_A: dict(existing), TASK_B: dict(existing)})
    kept = import_formal_memory.merge({TASK_A: 1000}, directory, source="ci-1")
    assert kept.kept == [TASK_A]
    assert _read(directory, "t0.json")[TASK_A]["memory_peak_bytes"] == 5000
    raised = import_formal_memory.merge({TASK_A: 9000}, directory, source="ci-2")
    assert raised.raised == [TASK_A]
    assert _read(directory, "t0.json")[TASK_A]["memory_peak_bytes"] == 9000
    lowered = import_formal_memory.merge(
        {TASK_B: 1000}, directory, source="ci-3", allow_lower=True
    )
    assert lowered.lowered == [TASK_B]
    assert _read(directory, "t1.json")[TASK_B]["memory_peak_bytes"] == 1000


def test_import_does_not_lower_a_float_valued_existing_peak(tmp_path: Path) -> None:
    """A valid float peak (read upward by the scheduler) counts as existing."""
    existing = {"seconds": 3.0, "source": "s", "memory_peak_bytes": 5000.0}
    directory = _fixtures(tmp_path, {TASK_A: existing})
    summary = import_formal_memory.merge({TASK_A: 1000}, directory, source="ci-1")
    assert summary.kept == [TASK_A] and not summary.added
    assert _read(directory, "t0.json")[TASK_A]["memory_peak_bytes"] == 5000.0
    assert import_formal_memory.coverage(directory) == (1, 1)


def test_import_reports_unknown_tasks_and_dry_run_writes_nothing(
    tmp_path: Path,
) -> None:
    """Unknown ids are skipped; a dry run leaves the fixtures untouched."""
    directory = _fixtures(tmp_path, {TASK_A: {"seconds": 3.0, "source": "s"}})
    before = (directory / "measurements/test_x/t0.json").read_text()
    summary = import_formal_memory.merge(
        {TASK_A: 10, "tests/other.py::missing": 20},
        directory,
        source="ci-1",
        dry_run=True,
    )
    assert summary.added == [TASK_A]
    assert summary.unknown == ["tests/other.py::missing"]
    assert (directory / "measurements/test_x/t0.json").read_text() == before


def test_import_cli_reads_directory_takes_max_and_prints_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The command merges every jsonl under a directory and summarises."""
    directory = _fixtures(
        tmp_path,
        {
            TASK_A: {"seconds": 3.0, "source": "s"},
            TASK_B: {"seconds": 4.0, "source": "s"},
        },
    )
    records = tmp_path / "records" / "formal-memory-shard"
    ci_formal_memory.append_record(records / "a.jsonl", _record(TASK_A, 100))
    ci_formal_memory.append_record(records / "b.jsonl", _record(TASK_A, 300))
    rc = import_formal_memory.main(
        [
            str(tmp_path / "records"),
            "--fixtures",
            str(directory),
            "--margin",
            "1.0",
            "--source",
            "ci-5",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert _read(directory, "t0.json")[TASK_A]["memory_peak_bytes"] == 300
    assert "added: 1" in out
    assert "fixtures with memory_peak_bytes: 1 of 2" in out


def test_import_cli_rejects_margin_below_one_and_missing_input(
    tmp_path: Path,
) -> None:
    """A margin under 1.0 and a call with no input are usage errors."""
    with pytest.raises(SystemExit):
        import_formal_memory.main([str(tmp_path), "--margin", "0.9"])
    with pytest.raises(SystemExit):
        import_formal_memory.main([])


def test_import_cli_help_describes_whole_file_overlap_opt_in(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Help describes file-wide eligibility and inheritance of combined peaks."""
    with pytest.raises(SystemExit) as exc:
        import_formal_memory.main(["--help"])
    assert exc.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "every record in a file that reports overlap" in help_text
    assert "inherit the combined peak of earlier overlapping tasks" in help_text


def test_import_downloads_a_run_with_gh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--run downloads the formal-memory artifacts into a scratch directory."""
    directory = _fixtures(tmp_path, {TASK_A: {"seconds": 3.0, "source": "s"}})
    calls: list[list[str]] = []

    def fake_run(command: list[str], check: bool) -> None:
        calls.append(command)
        target = Path(command[command.index("--dir") + 1]) / "formal-memory-x"
        ci_formal_memory.append_record(target / "records.jsonl", _record(TASK_A, 40))

    monkeypatch.setattr(import_formal_memory.subprocess, "run", fake_run)
    rc = import_formal_memory.main(
        ["--run", "123", "--fixtures", str(directory), "--margin", "1.0"]
    )
    assert rc == 0
    assert calls[0][:4] == ["gh", "run", "download", "123"]
    assert "formal-memory-*" in calls[0]
    record = _read(directory, "t0.json")[TASK_A]
    assert record["memory_peak_bytes"] == 40
    assert record["memory_source"] == "ci-123"


def test_formal_memory_budget_is_defined_once() -> None:
    """The runner's default budget is the one in ci_formal, not a copy."""
    assert (
        ci_parallel.DEFAULT_FORMAL_MEMORY_BUDGET_BYTES
        == ci_formal.FORMAL_MEMORY_BUDGET_BYTES
    )
    source = Path(ci_parallel.__file__).read_text()
    assert "12_000_000_000" not in source


@pytest.mark.parametrize(
    ("outcomes", "expected"),
    [(["passed", "skipped"], "true"), (["skipped"], "false"), ([], None)],
)
def test_formal_upload_uses_queue_outcomes(
    tmp_path: Path, outcomes: list[str], expected: str | None
) -> None:
    """A missing memory file cannot suppress an upload after a fresh pass."""
    steps = workflow_jobs()["test-formal"]["steps"]
    summary = next(s for s in steps if s.get("id") == "proof-summary")
    upload = next(
        s["with"]
        for s in steps
        if s.get("with", {}).get("path") == "formal-memory-records.jsonl"
    )
    assert (
        "steps.proof-summary.outputs.fresh == 'true' && 'error'"
        in upload["if-no-files-found"]
    )
    (tmp_path / "formal-queue.json").write_text(
        json.dumps({"tasks": [{"outcome": outcome} for outcome in outcomes]})
    )
    output = tmp_path / "output"
    command = (
        summary["run"]
        .replace(
            "tests/ci_reuse.py", str(Path(__file__).with_name("ci_reuse.py").resolve())
        )
        .replace(
            "tests/ci_formal.py",
            str(Path(__file__).with_name("ci_formal.py").resolve()),
        )
    )
    status = subprocess.run(
        ["bash", "-ec", command],
        cwd=tmp_path,
        env={
            **os.environ,
            "CHECK_QUEUE": "true",
            "SHARD": "example",
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
            "FROST_REUSE_REPORT": "ci-reuse-report.jsonl",
        },
    ).returncode
    if expected is None:
        assert status != 0
    else:
        assert status == 0
        assert output.read_text().strip() == f"fresh={expected}"
