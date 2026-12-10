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

"""Tests for the CI memory record writer and the fixture import script."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

import ci_formal
import ci_formal_memory
import ci_parallel
import import_formal_memory

TASK_A = "tests/test_x.py::test_a[one]"
TASK_B = "tests/test_x.py::test_a[two]"


def _record(
    task: str, peak: int, method: str = ci_formal_memory.METHOD_CGROUP
) -> dict[str, Any]:
    return ci_formal_memory.make_record(
        task, peak, 1.5, method, samples=3, max_overlap=1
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


def test_collect_peaks_applies_method_margin_and_takes_the_maximum(
    tmp_path: Path,
) -> None:
    """Each record is scaled by its method's margin; repeats keep the largest."""
    path = tmp_path / "r.jsonl"
    ci_formal_memory.append_record(path, _record(TASK_A, 1000))
    ci_formal_memory.append_record(
        path,
        _record(TASK_A, 1050, ci_formal_memory.METHOD_RSS),
    )
    ci_formal_memory.append_record(path, _record(TASK_B, 1000))
    peaks = import_formal_memory.collect_peaks([path])
    assert peaks[TASK_A] == 1260  # 1050 * 1.20 beats 1000 * 1.10
    assert peaks[TASK_B] == 1100
    assert import_formal_memory.collect_peaks([path], margin=1.0) == {
        TASK_A: 1050,
        TASK_B: 1000,
    }


def test_choose_peak_uses_container_numbers_only_when_the_task_runs_alone() -> None:
    """Serial tasks use the container sample (exact when its peak rose); overlap uses RSS."""
    choose = ci_formal_memory.choose_peak
    assert choose(500, 900, 800, 800, 1) == (900, ci_formal_memory.METHOD_CGROUP)
    assert choose(500, 900, 800, 950, 1) == (950, ci_formal_memory.METHOD_CGROUP)
    assert choose(500, 900, 1000, 1000, 1) == (900, ci_formal_memory.METHOD_CGROUP)
    assert choose(500, 900, None, None, 1) == (900, ci_formal_memory.METHOD_CGROUP)
    assert choose(500, 900, 800, 950, 2) == (500, ci_formal_memory.METHOD_RSS)
    assert choose(500, None, None, None, 1) == (500, ci_formal_memory.METHOD_RSS)
    assert choose(None, None, None, None, 1) is None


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
