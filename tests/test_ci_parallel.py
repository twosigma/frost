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

"""Unit tests for the repository's parallel CI task runner and split watches."""

from __future__ import annotations

import importlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import ci_formal
import ci_parallel
import ci_parallel_worker
import ci_reuse


PEER_CLAIM_BARRIER = """\
import os
import time
from pathlib import Path

import pytest


def wait_for_peer_claim() -> None:
    if int(os.environ['FROST_PARALLEL_WORKERS']) < 2:
        pytest.exit('runner planned fewer than two workers', returncode=1)
    queue_dir = Path(os.environ['FROST_PARALLEL_QUEUE_DIR'])
    worker = os.environ['FROST_PARALLEL_WORKER_ID']
    claim = queue_dir / f'claimed-{worker}'
    claim.touch()
    deadline = time.monotonic() + 60
    while not any(peer != claim for peer in queue_dir.glob('claimed-*')):
        if time.monotonic() >= deadline:
            claim.unlink()
            pytest.exit('second worker claim timed out', returncode=1)
        time.sleep(0.01)


"""


@pytest.fixture(autouse=True)
def _bounded_slot_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make a slot that is never released fail a worker instead of hanging the suite."""
    monkeypatch.setenv("FROST_PARALLEL_CLAIM_TIMEOUT_SEC", "60")


def test_worker_fails_when_a_slot_is_never_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker waiting on a slot held forever raises once the claim timeout passes."""
    monkeypatch.setenv("FROST_PARALLEL_CLAIM_TIMEOUT_SEC", "0.3")
    monkeypatch.setenv("FROST_PARALLEL_POLL_SEC", "0.01")
    state = {
        "pending": ["t::next"],
        "running": {
            "1": {"nodeid": "t::held", "memory_bytes": None, "exclusive": True}
        },
        "memory_bytes": {"t::next": 10},
        "memory_budget_bytes": 100,
    }
    (tmp_path / "queue.json").write_text(json.dumps(state))
    plugin = ci_parallel_worker._ParallelWorkerPlugin(tmp_path, "0")
    now = iter((0.0, 0.1, 0.4))
    polls: list[float] = []
    monkeypatch.setattr(
        ci_parallel_worker,
        "time",
        SimpleNamespace(monotonic=lambda: next(now), sleep=polls.append),
    )
    with pytest.raises(RuntimeError, match="never released"):
        plugin._claim_next()
    assert polls == [0.01]


@pytest.fixture
def launched_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[list[subprocess.Popen[str]]]:
    """Record real worker exit statuses and clean up workers left by the runner."""
    popen = ci_parallel.subprocess.Popen
    workers: list[subprocess.Popen[str]] = []

    def launch(*args: Any, **kwargs: Any) -> subprocess.Popen[str]:
        process = popen(*args, **kwargs)
        workers.append(process)
        return process

    monkeypatch.setattr(ci_parallel.subprocess, "Popen", launch)
    try:
        yield workers
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.kill()
                worker.wait(timeout=60)


def test_order_longest_first_uses_estimates_and_stable_tiebreak() -> None:
    """Longest-first scheduling starts slow tasks first and breaks ties deterministically."""
    nodes = [
        "tests/t.py::test_a[fast]",
        "tests/t.py::test_a[slow]",
        "tests/t.py::test_a[med]",
        "tests/t.py::test_a[unknown_b]",
        "tests/t.py::test_a[unknown_a]",
    ]
    estimates = {"slow": 500.0, "med": 100.0, "fast": 5.0}
    ordered = ci_parallel._order_longest_first(nodes, estimates, by_test_name=True)
    assert ordered == [
        "tests/t.py::test_a[slow]",
        "tests/t.py::test_a[med]",
        "tests/t.py::test_a[fast]",
        "tests/t.py::test_a[unknown_a]",
        "tests/t.py::test_a[unknown_b]",
    ]


@pytest.mark.parametrize("fail_idx", [-1, 3], ids=["success", "failure"])
def test_parallel_formal_runner_executes_all_nodes_and_propagates_failure(
    tmp_path: Path, fail_idx: int
) -> None:
    """Both runs report every node across workers and propagate the exit status."""
    # Keep the first claimant busy until a peer claims a node. Exit the worker
    # immediately if the runner planned only one, or after one startup deadline
    # if it planned several and no peer claims a node.
    suite = tmp_path / "test_sample_par.py"
    suite.write_text(
        PEER_CLAIM_BARRIER
        + f"""\
@pytest.mark.parametrize('idx', range(6))
def test_case(idx: int) -> None:
    wait_for_peer_claim()
    assert idx != {fail_idx}, 'injected failure'
"""
    )
    report = tmp_path / "report.json"
    rc = ci_parallel.main(
        [
            "formal",
            "--workers",
            "3",
            "--memory-budget-bytes",
            "0",
            "--report-json",
            str(report),
            "--",
            "pytest",
            "--rootdir",
            str(tmp_path),
            str(suite),
            "-v",
        ]
    )
    data = json.loads(report.read_text())
    assert len({task["worker"] for task in data["tasks"]}) >= 2
    assert data["workers"] == 3
    assert len(data["tasks"]) == 6
    assert data["missing"] == []
    outcomes = {task["nodeid"]: task["outcome"] for task in data["tasks"]}
    assert outcomes == {
        f"{suite.name}::test_case[{idx}]": "failed" if idx == fail_idx else "passed"
        for idx in range(6)
    }
    assert (rc != 0) == (fail_idx >= 0)


def test_formal_queue_records_its_own_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Record the live selection and discard it after collection errors."""
    words = ci_formal._ALLOWED_WORKFLOW_WORDS | {"test_selected"}
    monkeypatch.setattr(ci_formal, "_ALLOWED_WORKFLOW_WORDS", words)
    reuse = tmp_path / "reuse"
    monkeypatch.setenv("FROST_REUSE_DIR", str(reuse))
    monkeypatch.setenv("FROST_REUSE_TOOLS_ID", "image-for-formal-selection-test")
    suite = tmp_path / "test_formal_collection.py"
    suite.write_text("def test_selected(): pass\ndef test_excluded(): assert False\n")
    report = tmp_path / "report.json"
    args = [
        "formal",
        "--record-selection",
        "test_selected",
        "--report-json",
        str(report),
        "--",
        "pytest",
        "--rootdir",
        str(tmp_path),
        str(suite),
        "-k",
        "test_selected",
    ]
    assert ci_parallel.main(args) == 0
    path = reuse / ci_reuse.RECORD_NAME
    record = json.loads(path.read_text())
    nodes = [task["nodeid"] for task in json.loads(report.read_text())["tasks"]]
    assert nodes == [f"{suite.name}::test_selected"] == record["nodes"]
    assert record["roster"] == ci_reuse.roster_digest(nodes)
    suite.write_text("raise RuntimeError('cannot collect')\n")
    assert ci_parallel.main(args) != 0
    assert not path.exists()


def test_parallel_commands_runner_isolates_workdirs_and_propagates_status(
    tmp_path: Path,
) -> None:
    """Parallel shell commands receive distinct workdirs and report failures."""
    out_file = tmp_path / "dirs.txt"
    cmds = [
        f'echo "$FROST_COCOTB_WORK_DIR" >> {out_file}',
        f'echo "$FROST_COCOTB_WORK_DIR" >> {out_file}',
        f'echo "$FROST_COCOTB_WORK_DIR" >> {out_file}',
    ]
    assert ci_parallel.main(["commands", "--workers", "3", "--", *cmds]) == 0
    dirs = [line.strip() for line in out_file.read_text().splitlines() if line.strip()]
    assert len(dirs) == 3
    # Every worker directory is cleaned up on exit.
    assert all(not Path(d).exists() for d in dirs)

    assert ci_parallel.main(["commands", "--workers", "2", "--", "true", "false"]) != 0


def test_commands_mode_decodes_non_utf8_and_reports_nonzero_exit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Non-UTF-8 output is decoded with replacement and never drops a failing command."""
    bad_cmd = (
        f"{sys.executable} -c "
        '\'import sys; sys.stdout.buffer.write(b"bad\\xffbyte\\n"); '
        "sys.stdout.buffer.flush(); sys.exit(3)'"
    )
    report = tmp_path / "nonutf8_fail.json"
    rc = ci_parallel.main(
        [
            "commands",
            "--workers",
            "2",
            "--report-json",
            str(report),
            "--",
            "true",
            bad_cmd,
        ]
    )
    out = capsys.readouterr().out
    assert rc == 1
    assert "\ufffd" in out
    data = json.loads(report.read_text())
    assert data["missing"] == []
    by_idx = {task["cmd_idx"]: task for task in data["tasks"]}
    assert by_idx[0]["outcome"] == "passed"
    assert by_idx[1]["outcome"] == "failed"

    ok_nonutf8 = (
        f"{sys.executable} -c "
        '\'import sys; sys.stdout.buffer.write(b"ok\\xffbyte\\n"); '
        "sys.stdout.buffer.flush()'"
    )
    ok_report = tmp_path / "nonutf8_ok.json"
    assert (
        ci_parallel.main(
            [
                "commands",
                "--workers",
                "2",
                "--report-json",
                str(ok_report),
                "--",
                "true",
                ok_nonutf8,
            ]
        )
        == 0
    )
    ok_data = json.loads(ok_report.read_text())
    assert ok_data["missing"] == []
    assert all(task["outcome"] == "passed" for task in ok_data["tasks"])


def test_commands_mode_nonzero_exit_returns_failure(tmp_path: Path) -> None:
    """Any command exiting non-zero fails the run and records its status."""
    report = tmp_path / "nonzero.json"
    rc = ci_parallel.main(
        [
            "commands",
            "--workers",
            "2",
            "--report-json",
            str(report),
            "--",
            "true",
            "exit 7",
        ]
    )
    assert rc == 1
    data = json.loads(report.read_text())
    assert data["missing"] == []
    outcomes = {task["cmd_idx"]: task["outcome"] for task in data["tasks"]}
    assert outcomes == {0: "passed", 1: "failed"}


def test_commands_mode_records_worker_exception_and_kills_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    launched_workers: list[subprocess.Popen[str]],
) -> None:
    """A worker-thread exception kills the child, records an error, and exits non-zero."""

    def explode(stream: Any, _prefix: str, _lock: threading.Lock) -> None:
        stream.close()
        raise RuntimeError("injected stream boom")

    monkeypatch.setattr(ci_parallel, "_stream_pipe", explode)
    report = tmp_path / "worker_exc.json"
    rc = ci_parallel.main(
        [
            "commands",
            "--workers",
            "2",
            "--report-json",
            str(report),
            "--",
            "exec sleep 120",
            "exec sleep 120",
        ]
    )
    assert rc == 1
    assert [worker.returncode for worker in launched_workers] == [-signal.SIGKILL] * 2
    data = json.loads(report.read_text())
    assert data["missing"] == []
    assert len(data["tasks"]) == 2
    assert all(task["outcome"] == "error" for task in data["tasks"])
    assert all("injected stream boom" in task["error"] for task in data["tasks"])


def test_commands_mode_fails_on_missing_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unreported commands fail the run via the missing-task check."""

    class _NoOpThread:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def start(self) -> None:
            pass

        def join(self) -> None:
            pass

    monkeypatch.setattr(ci_parallel.threading, "Thread", _NoOpThread)
    report = tmp_path / "missing_cmds.json"
    rc = ci_parallel.main(
        [
            "commands",
            "--workers",
            "2",
            "--report-json",
            str(report),
            "--",
            "true",
            "true",
        ]
    )
    assert rc == 1
    data = json.loads(report.read_text())
    assert data["tasks"] == []
    assert len(data["missing"]) == 2


@pytest.mark.parametrize("names", [[], ["hello_world"] * 2, ["unknown_registry_key"]])
def test_named_runner_requires_distinct_registry_keys(names: list[str]) -> None:
    """Reject invalid names before starting any workers."""
    assert ci_parallel.run_cocotb_names_parallel(1, names) == 2


@pytest.mark.parametrize("dispatched", [["hello_world"], ["hello_world"] * 2])
def test_named_runner_requires_one_completion_per_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dispatched: list[str]
) -> None:
    """A second pass for one key cannot replace a missing pass for another."""
    (tmp_path / "test_run_cocotb.py").write_text("pass\n")
    monkeypatch.setattr(ci_parallel, "TESTS", tmp_path)
    monkeypatch.setattr(
        ci_parallel, "_order_longest_first", lambda *a, **kw: dispatched
    )
    monkeypatch.setattr(ci_parallel, "_cocotb_duration_estimates", lambda _cfg: {})
    report = tmp_path / "report.json"
    assert (
        ci_parallel.run_cocotb_names_parallel(
            1, ["hello_world", "uart_echo"], str(report)
        )
        == 1
    )
    data = json.loads(report.read_text())
    assert data["missing"] == ["uart_echo"]
    assert data["extra"] == dispatched[1:]
    assert [task["nodeid"] for task in data["tasks"]] == dispatched
    assert all(task["outcome"] == "passed" for task in data["tasks"])


def test_cocotb_names_mode_handles_non_utf8_and_worker_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    launched_workers: list[subprocess.Popen[str]],
) -> None:
    """cocotb-names decodes non-UTF-8 output cleanly and records worker exceptions."""
    fake_tests = tmp_path / "fake_tests"
    fake_tests.mkdir()
    (fake_tests / "test_run_cocotb.py").write_text(
        "import signal, sys\n"
        "name = sys.argv[1]\n"
        "if name == 'uart_echo':\n"
        "    sys.stdout.buffer.write(b'bad\\xff\\n')\n"
        "    sys.stdout.buffer.flush()\n"
        "    sys.exit(3)\n"
        "if name == 'coremark':\n"
        "    signal.alarm(120)\n"
        "    signal.pause()\n"
    )
    monkeypatch.setattr(ci_parallel, "TESTS", fake_tests)
    monkeypatch.setattr(
        ci_parallel, "_local_model_stats", lambda _names, _env: (set(), 1)
    )
    monkeypatch.setattr(ci_parallel, "_cocotb_duration_estimates", lambda _cfg: {})

    report = tmp_path / "names_nonutf8.json"
    rc = ci_parallel.main(
        [
            "cocotb-names",
            "--workers",
            "2",
            "--report-json",
            str(report),
            "--",
            "hello_world",
            "uart_echo",
        ]
    )
    assert rc == 1
    data = json.loads(report.read_text())
    assert data["missing"] == []
    outcomes = {task["nodeid"]: task["outcome"] for task in data["tasks"]}
    assert outcomes == {"hello_world": "passed", "uart_echo": "failed"}

    def explode(stream: Any, _prefix: str, _lock: threading.Lock) -> None:
        stream.close()
        raise RuntimeError("cocotb worker boom")

    monkeypatch.setattr(ci_parallel, "_stream_pipe", explode)
    exc_report = tmp_path / "names_exc.json"
    launched_workers.clear()
    exc_rc = ci_parallel.main(
        [
            "cocotb-names",
            "--workers",
            "1",
            "--report-json",
            str(exc_report),
            "--",
            "coremark",
        ]
    )
    assert exc_rc == 1
    assert [worker.returncode for worker in launched_workers] == [-signal.SIGKILL]
    exc_data = json.loads(exc_report.read_text())
    assert exc_data["missing"] == []
    assert exc_data["tasks"][0]["outcome"] == "error"
    assert "cocotb worker boom" in exc_data["tasks"][0]["error"]


def test_pytest_parallel_handles_non_utf8_and_worker_crash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Pytest parallel modes decode non-UTF-8 output and catch hard worker exits."""
    suite = tmp_path / "test_nonutf8_and_crash.py"
    suite.write_text(
        "import os, sys, pytest\n\n"
        "@pytest.mark.parametrize('case', ['ok_bytes', 'fail_bytes', 'crash'])\n"
        "def test_behavior(case: str, capsys: pytest.CaptureFixture[str]) -> None:\n"
        "    if case == 'ok_bytes':\n"
        "        with capsys.disabled():\n"
        "            sys.stdout.buffer.write(b'ok\\xff\\n')\n"
        "            sys.stdout.buffer.flush()\n"
        "    elif case == 'fail_bytes':\n"
        "        with capsys.disabled():\n"
        "            sys.stdout.buffer.write(b'fail\\xff\\n')\n"
        "            sys.stdout.buffer.flush()\n"
        "        if os.environ.get('DO_FAIL') == '1':\n"
        "            assert False, 'failed after raw byte'\n"
        "    elif case == 'crash' and os.environ.get('DO_CRASH') == '1':\n"
        "        os._exit(137)\n"
    )
    ok_report = tmp_path / "pytest_ok.json"
    assert (
        ci_parallel.main(
            [
                "formal",
                "--workers",
                "2",
                "--report-json",
                str(ok_report),
                "--",
                "pytest",
                str(suite),
                "-s",
            ]
        )
        == 0
    )
    assert "\ufffd" in capsys.readouterr().out
    assert json.loads(ok_report.read_text())["missing"] == []

    monkey = pytest.MonkeyPatch()
    monkey.setenv("DO_FAIL", "1")
    fail_report = tmp_path / "pytest_fail.json"
    try:
        rc = ci_parallel.main(
            [
                "formal",
                "--workers",
                "2",
                "--report-json",
                str(fail_report),
                "--",
                "pytest",
                str(suite),
                "-s",
            ]
        )
    finally:
        monkey.undo()
    assert rc == 1
    fail_data = json.loads(fail_report.read_text())
    assert fail_data["missing"] == []
    outcomes = {
        task["nodeid"].rsplit("[", 1)[-1][:-1]: task["outcome"]
        for task in fail_data["tasks"]
    }
    assert outcomes["fail_bytes"] == "failed"

    monkey = pytest.MonkeyPatch()
    monkey.setenv("DO_CRASH", "1")
    crash_report = tmp_path / "pytest_crash.json"
    try:
        crash_rc = ci_parallel.main(
            [
                "formal",
                "--workers",
                "2",
                "--report-json",
                str(crash_report),
                "--",
                "pytest",
                str(suite),
            ]
        )
    finally:
        monkey.undo()
    assert crash_rc == 1
    crash_data = json.loads(crash_report.read_text())
    assert any(node.endswith("[crash]") for node in crash_data["missing"])


def test_crypto_irq_case_mask_partitions_sha_expectations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Case masks select disjoint SHA-512 and SHA-256 verification sets."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "verif"))
    watch_cls = importlib.import_module(
        "cocotb_tests.vector.crypto_irq_watch"
    ).CryptoIrqWatch
    monkeypatch.delenv("FROST_CRYPTO_IRQ_CASE_MASK", raising=False)
    full = watch_cls.expected_sha_cases()
    assert full == {(f6, sew) for f6 in (0x2D, 0x2E, 0x2F) for sew in (2, 3)}

    monkeypatch.setenv("FROST_CRYPTO_IRQ_CASE_MASK", "0x038")
    sha512 = watch_cls.expected_sha_cases()
    assert sha512 == {(0x2D, 3), (0x2E, 3), (0x2F, 3)}

    monkeypatch.setenv("FROST_CRYPTO_IRQ_CASE_MASK", "0x1c7")
    sha256 = watch_cls.expected_sha_cases()
    assert sha256 == {(0x2D, 2), (0x2E, 2), (0x2F, 2)}

    assert sha512.isdisjoint(sha256)
    assert sha512 | sha256 == full

    monkeypatch.setenv("FROST_CRYPTO_IRQ_CASE_MASK", "0")
    with pytest.raises(ValueError, match="invalid FROST_CRYPTO_IRQ_CASE_MASK"):
        watch_cls.expected_sha_cases()


def test_parallel_modes_export_active_worker_count_for_startup_sweeps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All parallel modes export FROST_PARALLEL_WORKERS matching active_workers."""
    out_cmds = tmp_path / "cmds_workers.txt"
    rc = ci_parallel.main(
        [
            "commands",
            "--workers",
            "3",
            "--",
            f"echo $FROST_PARALLEL_WORKERS >> {out_cmds}",
            f"echo $FROST_PARALLEL_WORKERS >> {out_cmds}",
        ]
    )
    assert rc == 0
    assert out_cmds.read_text().splitlines() == ["2", "2"]

    fake_tests = tmp_path / "fake_tests"
    fake_tests.mkdir()
    out_names = tmp_path / "names_workers.txt"
    (fake_tests / "test_run_cocotb.py").write_text(
        "import os\n"
        f"with open({str(out_names)!r}, 'a') as f:\n"
        "    f.write(os.environ.get('FROST_PARALLEL_WORKERS', '') + '\\n')\n"
    )
    monkeypatch.setattr(ci_parallel, "TESTS", fake_tests)
    monkeypatch.setattr(
        ci_parallel, "_local_model_stats", lambda _names, _env: (set(), 1)
    )
    monkeypatch.setattr(ci_parallel, "_cocotb_duration_estimates", lambda _cfg: {})
    rc = ci_parallel.main(
        [
            "cocotb-names",
            "--workers",
            "4",
            "--",
            "hello_world",
            "uart_echo",
            "coremark",
        ]
    )
    assert rc == 0
    assert out_names.read_text().splitlines() == ["3", "3", "3"]

    suite = tmp_path / "test_worker_env.py"
    out_pytest = tmp_path / "pytest_workers.txt"
    suite.write_text(
        "import os, pytest\n\n"
        "@pytest.mark.parametrize('test_name', ['hello_world', 'uart_echo', 'uart_burst'])\n"
        "def test_case(test_name: str) -> None:\n"
        f"    with open({str(out_pytest)!r}, 'a') as f:\n"
        "        f.write(os.environ.get('FROST_PARALLEL_WORKERS', '') + '\\n')\n"
    )
    planned: list[tuple[list[str], int | None]] = []
    import random_start_sweep

    monkeypatch.setattr(
        random_start_sweep,
        "plan_startup_sweeps",
        lambda names, *, parallel_workers=None: planned.append(
            (list(names), parallel_workers)
        ),
    )
    monkeypatch.setattr(
        ci_parallel, "TESTS", Path(ci_parallel.__file__).resolve().parent
    )
    monkeypatch.setenv("FROST_STARTUP_SWEEP", "1")
    monkeypatch.setenv("FROST_COCOTB_MEM_CONFIG", "bram")
    rc = ci_parallel.main(
        [
            "cocotb",
            "--workers",
            "4",
            "--",
            "pytest",
            str(suite),
        ]
    )
    assert rc == 0
    assert out_pytest.read_text().splitlines() == ["3", "3", "3"]
    assert len(planned) == 1
    assert set(planned[0][0]) == {"hello_world", "uart_echo", "uart_burst"}
    assert planned[0][1] == 3


def test_select_next_task_enforces_memory_budget_and_exclusive_rules() -> None:
    """Memory-aware selection bounds concurrent sums and isolates unrecorded/oversized tasks."""
    budget = 12_000_000_000
    mem: dict[str, int | None] = {
        "heavy_a": 10_750_000_000,
        "heavy_b": 7_350_000_000,
        "med_a": 3_500_000_000,
        "cover_a": 1_180_000_000,
        "tiny_a": 500_000_000,
        "unknown": None,
        "over_budget": 12_700_000_000,
    }
    assert ci_parallel_worker.select_next_task([], {}, mem, budget) == ("done", None)
    assert ci_parallel_worker.select_next_task(["heavy_a"], {}, mem, 0) == ("run", 0)

    # With heavy_a (10.75 GB) running, heavy_b (7.35 GB) and med_a (3.50 GB)
    # do not fit, while cover_a (1.18 GB -> 11.93 GB <= 12.0 GB) backfills.
    running_heavy = {
        "0": {"nodeid": "heavy_a", "memory_bytes": mem["heavy_a"], "exclusive": False}
    }
    assert ci_parallel_worker.select_next_task(
        ["heavy_b", "med_a", "cover_a", "tiny_a"], running_heavy, mem, budget
    ) == ("run", 2)

    # Once heavy_a + cover_a (11.93 GB) are running, even tiny_a (0.50 GB) waits.
    running_full = {
        **running_heavy,
        "1": {"nodeid": "cover_a", "memory_bytes": mem["cover_a"], "exclusive": False},
    }
    assert ci_parallel_worker.select_next_task(
        ["heavy_b", "tiny_a"], running_full, mem, budget
    ) == ("wait", None)

    # Unrecorded and over-budget tasks must wait until nothing is running.
    assert ci_parallel_worker.select_next_task(
        ["unknown", "over_budget"], running_heavy, mem, budget
    ) == ("wait", None)
    assert ci_parallel_worker.select_next_task(
        ["unknown", "tiny_a"], {}, mem, budget
    ) == ("run", 0)
    assert ci_parallel_worker.select_next_task(
        ["over_budget", "tiny_a"], {}, mem, budget
    ) == ("run", 0)

    # While an exclusive task runs, no other task (not even tiny_a) may start.
    running_excl = {"0": {"nodeid": "unknown", "memory_bytes": None, "exclusive": True}}
    assert ci_parallel_worker.select_next_task(
        ["tiny_a"], running_excl, mem, budget
    ) == ("wait", None)


def test_worker_tracks_each_tasks_max_overlap_at_queue_transitions(
    tmp_path: Path,
) -> None:
    """New claims raise active tasks' maxima and reuse starts a fresh maximum."""
    (tmp_path / "queue.json").write_text(json.dumps(["a", "b", "c", "d", "e"]))
    first, second, third = (
        ci_parallel_worker._ParallelWorkerPlugin(tmp_path, str(i)) for i in range(3)
    )
    release = ci_parallel_worker.release_worker_slot
    assert first._claim_next() == ("a", None, False)
    assert second._claim_next() == ("b", None, False)
    assert third._claim_next() == ("c", None, False)
    assert release(tmp_path, "1") == 3
    assert release(tmp_path, "1") is None
    assert release(tmp_path, "2") == 3

    assert second._claim_next() == ("d", None, False)
    assert release(tmp_path, "1") == 2
    assert release(tmp_path, "0") == 3

    assert second._claim_next() == ("e", None, False)
    assert release(tmp_path, "1") == 1
    assert first._claim_next() is None


def test_worker_tracks_overlap_under_concurrent_claims_and_releases(
    tmp_path: Path,
) -> None:
    """Preserve each task's full overlap across repeated concurrent queue updates."""
    workers = 4
    rounds = 20
    nodes = [f"task-{n}" for n in range(workers * rounds)]
    queue = tmp_path / "queue.json"
    queue.write_text(json.dumps(nodes))
    phase = threading.Barrier(workers, timeout=30)

    def run_worker(index: int) -> list[tuple[str | None, int | None]]:
        worker_id = str(index)
        plugin = ci_parallel_worker._ParallelWorkerPlugin(tmp_path, worker_id)
        completed = []
        for _ in range(rounds):
            phase.wait()
            claim = plugin._claim_next()
            # All four slots must be occupied before any worker can release.
            phase.wait()
            overlap = ci_parallel_worker.release_worker_slot(tmp_path, worker_id)
            completed.append((claim[0] if claim is not None else None, overlap))
        return completed

    completed = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for batch in pool.map(run_worker, range(workers)):
            completed.extend(batch)

    assert {nodeid for nodeid, _ in completed} == set(nodes)
    assert {overlap for _, overlap in completed} == {workers}
    state = json.loads(queue.read_text())
    assert state["pending"] == []
    assert state["running"] == {}
    assert state["max_concurrent_workers"] == workers


def _peak_overlapping_memory(
    intervals: list[tuple[float, float, str]], peaks: dict[str, int | None]
) -> tuple[int, dict[str, int]]:
    """Return (max concurrent sum of known peaks, max overlap count per task)."""
    events: list[tuple[float, int, str]] = []
    for start, end, name in intervals:
        events.append((start, 1, name))
        events.append((end, -1, name))
    # Process endings before starts at identical timestamps.
    events.sort(key=lambda item: (item[0], item[1]))
    active: set[str] = set()
    max_mem = 0
    max_overlap: dict[str, int] = {name: 0 for _, _, name in intervals}
    for _t, delta, name in events:
        if delta > 0:
            active.add(name)
            known_sum = sum(pk for n in active if (pk := peaks.get(n)) is not None)
            max_mem = max(max_mem, known_sum)
            for item in active:
                max_overlap[item] = max(max_overlap[item], len(active))
        else:
            active.discard(name)
    return max_mem, max_overlap


def _write_memory_suite(
    suite: Path, trace: Path, cases: tuple[str, ...], peers: tuple[str, str]
) -> None:
    """Measure timed intervals and hold the two backfill cases for each other."""
    suite.write_text(
        "import fcntl\nimport json\n"
        + PEER_CLAIM_BARRIER
        + f"""\
@pytest.mark.parametrize('case', {cases!r})
def test_case(case: str) -> None:
    t0 = time.monotonic()
    if case in {peers!r}:
        wait_for_peer_claim()
    time.sleep(0.15)
    t1 = time.monotonic()
    with open({str(trace)!r}, 'a') as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        f.write(json.dumps([t0, t1, case]) + '\\n')
        f.flush()
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
"""
    )


def test_formal_memory_scheduler_prevents_heavy_overlap_and_backfills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Heavy tasks never exceed the budget together while small tasks backfill beside them."""
    trace_file = tmp_path / "intervals.jsonl"
    suite = tmp_path / "test_mem_pack.py"
    _write_memory_suite(
        suite,
        trace_file,
        ("heavy_a", "heavy_b", "heavy_c", "med_a", "cover_a", "cover_b"),
        ("heavy_a", "cover_a"),
    )
    # Match pytest's collected node ID format regardless of tmp_path location.
    _, collected, _ = ci_parallel._collect_pytest_nodes(
        [str(suite)], dict(ci_parallel.os.environ)
    )
    by_case = {ci_parallel._node_test_name(n): n for n in collected}
    peaks_by_case: dict[str, int | None] = {
        "heavy_a": 10_750_000_000,
        "heavy_b": 10_500_000_000,
        "heavy_c": 7_350_000_000,
        "med_a": 4_130_000_000,
        "cover_a": 1_180_000_000,
        "cover_b": 1_010_000_000,
    }
    durs_by_case = {
        "heavy_a": 267.0,
        "heavy_b": 226.0,
        "heavy_c": 180.0,
        "med_a": 138.0,
        "cover_a": 85.0,
        "cover_b": 84.0,
    }
    monkeypatch.setattr(
        ci_parallel,
        "_formal_memory_peaks",
        lambda: {by_case[k]: int(v) for k, v in peaks_by_case.items() if v is not None},
    )
    monkeypatch.setattr(
        ci_parallel,
        "_formal_duration_estimates",
        lambda: {by_case[k]: v for k, v in durs_by_case.items()},
    )
    monkeypatch.setenv("FROST_PARALLEL_POLL_SEC", "0.01")

    report = tmp_path / "mem_pack_report.json"
    rc = ci_parallel.main(
        [
            "formal",
            "--workers",
            "4",
            "--memory-budget-bytes",
            "12000000000",
            "--report-json",
            str(report),
            "--",
            "pytest",
            str(suite),
        ]
    )
    assert rc == 0
    data = json.loads(report.read_text())
    assert data["missing"] == []
    assert len(data["tasks"]) == 6
    assert data["memory_budget_bytes"] == 12_000_000_000
    assert data["max_scheduled_bytes"] <= 12_000_000_000
    assert data["max_concurrent_workers"] >= 2

    intervals = [
        (float(a), float(b), str(c))
        for a, b, c in (
            json.loads(line) for line in trace_file.read_text().splitlines()
        )
    ]
    max_wall_mem, max_overlap = _peak_overlapping_memory(intervals, peaks_by_case)
    assert max_wall_mem <= 12_000_000_000
    assert max_overlap["heavy_a"] == 2


def test_formal_memory_scheduler_runs_unrecorded_and_overbudget_tasks_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tasks without memory_peak_bytes or above budget run alone; small recorded tasks overlap."""
    trace_file = tmp_path / "exclusive_intervals.jsonl"
    suite = tmp_path / "test_mem_excl.py"
    _write_memory_suite(
        suite,
        trace_file,
        ("unknown_a", "unknown_b", "over_budget", "small_a", "small_b"),
        ("small_a", "small_b"),
    )
    _, collected, _ = ci_parallel._collect_pytest_nodes(
        [str(suite)], dict(ci_parallel.os.environ)
    )
    by_case = {ci_parallel._node_test_name(n): n for n in collected}
    peaks_by_case: dict[str, int | None] = {
        "unknown_a": None,
        "unknown_b": None,
        "over_budget": 12_700_000_000,
        "small_a": 1_000_000_000,
        "small_b": 1_000_000_000,
    }
    monkeypatch.setattr(
        ci_parallel,
        "_formal_memory_peaks",
        lambda: {by_case[k]: int(v) for k, v in peaks_by_case.items() if v is not None},
    )
    monkeypatch.setattr(ci_parallel, "_formal_duration_estimates", lambda: {})
    monkeypatch.setenv("FROST_PARALLEL_POLL_SEC", "0.01")

    report = tmp_path / "excl_report.json"
    rc = ci_parallel.main(
        [
            "formal",
            "--workers",
            "3",
            "--memory-budget-bytes",
            "12000000000",
            "--report-json",
            str(report),
            "--",
            "pytest",
            str(suite),
        ]
    )
    assert rc == 0
    data = json.loads(report.read_text())
    assert data["missing"] == []
    excl_by_case = {
        ci_parallel._node_test_name(t["nodeid"]): t["exclusive"] for t in data["tasks"]
    }
    assert excl_by_case == {
        "unknown_a": True,
        "unknown_b": True,
        "over_budget": True,
        "small_a": False,
        "small_b": False,
    }

    intervals = [
        (float(a), float(b), str(c))
        for a, b, c in (
            json.loads(line) for line in trace_file.read_text().splitlines()
        )
    ]
    _, max_overlap = _peak_overlapping_memory(intervals, peaks_by_case)
    assert max_overlap["unknown_a"] == 1
    assert max_overlap["unknown_b"] == 1
    assert max_overlap["over_budget"] == 1
    assert max_overlap["small_a"] == 2
    assert max_overlap["small_b"] == 2


def test_formal_memory_scheduler_unblocks_when_exclusive_worker_crashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If a worker hard-exits while holding an exclusive task, surviving workers do not hang."""
    suite = tmp_path / "test_excl_crash.py"
    suite.write_text(
        "import os, time, pytest\n\n"
        "@pytest.mark.parametrize('case', ['a_crash', 'b_ok', 'c_ok'])\n"
        "def test_case(case: str) -> None:\n"
        "    if case == 'a_crash':\n"
        "        os._exit(137)\n"
        "    time.sleep(0.05)\n"
    )
    monkeypatch.setattr(ci_parallel, "_formal_memory_peaks", lambda: {})
    monkeypatch.setattr(ci_parallel, "_formal_duration_estimates", lambda: {})
    monkeypatch.setenv("FROST_PARALLEL_POLL_SEC", "0.01")

    report = tmp_path / "excl_crash_report.json"
    started = time.monotonic()
    rc = ci_parallel.main(
        [
            "formal",
            "--workers",
            "2",
            "--memory-budget-bytes",
            "12000000000",
            "--report-json",
            str(report),
            "--",
            "pytest",
            str(suite),
        ]
    )
    assert time.monotonic() - started < 15.0
    assert rc == 1
    data = json.loads(report.read_text())
    assert any(node.endswith("[a_crash]") for node in data["missing"])
    passed = {ci_parallel._node_test_name(t["nodeid"]) for t in data["tasks"]}
    assert passed == {"b_ok", "c_ok"}


def test_cocotb_memory_scheduler_prevents_heavy_overlap_and_isolates_unknowns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cocotb mode enforces --memory-budget-bytes, backfills small benches, and isolates unrecorded tops."""
    trace_file = tmp_path / "cocotb_intervals.jsonl"
    suite = tmp_path / "test_cocotb_mem.py"
    _write_memory_suite(
        suite,
        trace_file,
        ("plat_a", "cpu_b", "stale_a", "small_a", "unrecorded"),
        ("plat_a", "stale_a"),
    )
    _, collected, _ = ci_parallel._collect_pytest_nodes(
        [str(suite)], dict(ci_parallel.os.environ)
    )
    by_case = {ci_parallel._node_test_name(n): n for n in collected}
    peaks_by_case: dict[str, int | None] = {
        "plat_a": 8_300_000_000,
        "cpu_b": 8_100_000_000,
        "stale_a": 2_800_000_000,
        "small_a": 1_500_000_000,
        "unrecorded": None,
    }
    monkeypatch.setattr(
        ci_parallel,
        "_cocotb_memory_peaks",
        lambda nodes: {
            n: peaks_by_case.get(ci_parallel._node_test_name(n)) for n in nodes
        },
    )
    monkeypatch.setattr(
        ci_parallel,
        "_cocotb_duration_estimates",
        lambda _mem: {
            "plat_a": 550.0,
            "cpu_b": 520.0,
            "stale_a": 400.0,
            "small_a": 100.0,
            "unrecorded": 50.0,
        },
    )
    monkeypatch.setenv("FROST_PARALLEL_POLL_SEC", "0.01")

    report = tmp_path / "cocotb_mem_report.json"
    rc = ci_parallel.main(
        [
            "cocotb",
            "--workers",
            "3",
            "--memory-budget-bytes",
            "11500000000",
            "--report-json",
            str(report),
            "--",
            "pytest",
            str(suite),
        ]
    )
    assert rc == 0
    data = json.loads(report.read_text())
    assert data["missing"] == []
    assert data["memory_budget_bytes"] == 11_500_000_000
    assert data["max_scheduled_bytes"] <= 11_500_000_000
    assert data["max_concurrent_workers"] >= 2
    excl_by_case = {
        ci_parallel._node_test_name(t["nodeid"]): t["exclusive"] for t in data["tasks"]
    }
    assert excl_by_case == {
        "plat_a": False,
        "cpu_b": False,
        "stale_a": False,
        "small_a": False,
        "unrecorded": True,
    }

    intervals = [
        (float(a), float(b), str(c))
        for a, b, c in (
            json.loads(line) for line in trace_file.read_text().splitlines()
        )
    ]
    max_wall_mem, max_overlap = _peak_overlapping_memory(intervals, peaks_by_case)
    assert max_wall_mem <= 11_500_000_000
    assert max_overlap["plat_a"] == 2
    assert max_overlap["unrecorded"] == 1
    assert by_case["plat_a"] in {t["nodeid"] for t in data["tasks"]}


def test_cocotb_memory_peaks_resolves_fixture_and_flags_unknown() -> None:
    """Fixture lookup resolves real unit toplevels and leaves unknown names None."""
    peaks = ci_parallel._cocotb_memory_peaks(
        [
            "tests/test_run_cocotb.py::TestUnitTests::test_unit[platform_dma_reset]",
            "tests/test_run_cocotb.py::TestUnitTests::test_unit[cpu_top_boundary]",
            "tests/test_run_cocotb.py::TestUnitTests::test_unit[vec_fd_fma]",
            "tests/test_run_cocotb.py::TestUnitTests::test_unit[vec_fp_contexts]",
            "tests/test_run_cocotb.py::TestUnitTests::test_unit[vec_fp_lane]",
            "tests/test_run_cocotb.py::TestUnitTests::test_unit[vec_ordered_add32]",
            "tests/test_run_cocotb.py::TestUnitTests::test_unit[nonexistent_unit]",
        ]
    )
    assert (
        peaks["tests/test_run_cocotb.py::TestUnitTests::test_unit[platform_dma_reset]"]
        == 5_800_000_000
    )
    assert (
        peaks["tests/test_run_cocotb.py::TestUnitTests::test_unit[cpu_top_boundary]"]
        == 5_300_000_000
    )
    for case in ("vec_fd_fma", "vec_fp_contexts", "vec_fp_lane", "vec_ordered_add32"):
        assert (
            peaks[f"tests/test_run_cocotb.py::TestUnitTests::test_unit[{case}]"]
            == 800_000_000
        )
    assert (
        peaks["tests/test_run_cocotb.py::TestUnitTests::test_unit[nonexistent_unit]"]
        is None
    )


def test_parallel_worker_records_and_prints_per_test_memory_peaks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Parallel pytest runs record per-test memory peaks in report JSON and stdout."""
    suite = tmp_path / "test_mem_log.py"
    suite.write_text(
        "import pytest\n\n"
        "@pytest.mark.parametrize('case', ['alpha', 'beta'])\n"
        "def test_unit(case: str) -> None:\n"
        "    assert case in {'alpha', 'beta'}\n"
    )
    report = tmp_path / "mem_log_report.json"
    rc = ci_parallel.main(
        [
            "formal",
            "--workers",
            "2",
            "--memory-budget-bytes",
            "0",
            "--report-json",
            str(report),
            "--",
            "pytest",
            str(suite),
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    data = json.loads(report.read_text())
    assert len(data["tasks"]) == 2
    for task in data["tasks"]:
        assert isinstance(task.get("rss_peak_bytes"), int)
        assert task["rss_peak_bytes"] > 0
        if ci_parallel_worker._read_cgroup_current_bytes() is not None:
            assert isinstance(task.get("cgroup_peak_bytes"), int)
            assert task["cgroup_peak_bytes"] > 0
    assert "rss_peak" in out
    if ci_parallel_worker._read_cgroup_current_bytes() is not None:
        assert "cgroup_peak" in out


def test_program_elf_path_follows_sw_mem_symlink_and_no_shared_elf_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cocotb ELF helpers read next to sw.mem so parallel workers never race."""
    repo_root = Path(__file__).resolve().parents[1]
    verif_dir = str(repo_root / "verif")
    if verif_dir not in sys.path:
        sys.path.insert(0, verif_dir)
    from cocotb_tests.test_real_program import program_elf_path

    # Parallel worker snapshot: sw.mem points into the worker's private copy.
    worker_dir = tmp_path / "w0"
    app_snap = worker_dir / "apps" / "fefuzz"
    app_snap.mkdir(parents=True)
    (app_snap / "sw.mem").write_text("@0 00000013\n")
    (app_snap / "sw.elf").write_bytes(b"\x7fELF")
    (worker_dir / "sw.mem").symlink_to("apps/fefuzz/sw.mem")
    monkeypatch.chdir(worker_dir)
    assert program_elf_path("fefuzz") == (app_snap / "sw.elf").resolve()

    # Serial run without a symlink falls back to the repository app build dir.
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    monkeypatch.chdir(plain_dir)
    assert program_elf_path("fefuzz") == (
        repo_root / "sw" / "apps" / "fefuzz" / "sw.elf"
    )

    # Guard against re-introducing direct shared sw/apps/.../sw.elf reads outside
    # the symlink-aware helpers.
    allowed_fallbacks = {
        "verif/cocotb_tests/debug/test_debug.py",
        "verif/cocotb_tests/test_real_program.py",
    }
    offenders: list[str] = []
    for py_file in sorted((repo_root / "verif" / "cocotb_tests").rglob("*.py")):
        rel = py_file.relative_to(repo_root).as_posix()
        if rel in allowed_fallbacks:
            continue
        text = py_file.read_text(encoding="utf-8")
        if "sw/apps/" in text and "sw.elf" in text:
            offenders.append(rel)
    assert not offenders, f"Direct shared sw/apps/.../sw.elf reads found: {offenders}"


@pytest.mark.parametrize("mode", ("commands", "cocotb-names"))
@pytest.mark.parametrize("separator", ([], ["--"]))
def test_empty_selection_is_rejected(
    mode: str, separator: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """An empty command or test-name list fails instead of reporting success."""
    assert ci_parallel.main([mode, "--workers", "2", *separator]) != 0
    assert "no " in capsys.readouterr().err


def test_skip_only_and_duplicate_completions_are_errors(tmp_path: Path) -> None:
    """Require one completion per ID and actual execution."""
    skipped = {"nodeid": "t::test_control", "outcome": "skipped"}
    passed = {"nodeid": "t::test_control", "outcome": "passed"}
    with pytest.raises(ValueError):
        ci_parallel.check_completions("cocotb", [skipped["nodeid"]], [skipped], None)
    with pytest.raises(ValueError):
        ci_parallel.check_completions(
            "cocotb", [passed["nodeid"]], [passed, passed], None
        )
    with pytest.raises(ValueError, match="Memory records"):
        ci_parallel.check_completions(
            "formal", [passed["nodeid"]], [passed], str(tmp_path / "absent")
        )


def test_only_formal_marker_skips_waive_measurements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation controls cannot claim a proof's reuse decision."""
    report = tmp_path / "reuse.jsonl"
    monkeypatch.setenv("FROST_REUSE_REPORT", str(report))
    report.write_text(
        json.dumps(
            {"kind": "formal", "test": "foo_bmc", "key": "key", "status": "reused"}
        )
    )
    for node in (
        "test_mutation.py::test_reject",
        "tests/test_run_formal.py::TestFormalVerification::test_formal[foo_bmc]",
    ):
        record = {"nodeid": node, "outcome": "skipped"}
        if "mutation" in node:
            with pytest.raises(ValueError, match="Unexpected formal"):
                ci_parallel.check_completions(
                    "formal", [node], [record], str(tmp_path / "absent")
                )
        else:
            ci_parallel.check_completions(
                "formal", [node], [record], str(tmp_path / "absent")
            )


def test_recorded_formal_run_needs_sby(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fail before collecting even a shard made entirely of mutation controls."""
    monkeypatch.setattr(ci_parallel.shutil, "which", lambda command: None)
    assert (
        ci_parallel.run_pytest_parallel(
            "formal", 1, ["pytest", "tests"], memory_records="memory.jsonl"
        )
        == 1
    )
    assert "require sby" in capsys.readouterr().err


def test_ddr_skips_must_match_the_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    """One passing DDR program cannot excuse a skip outside the exclusion list."""
    monkeypatch.setenv("FROST_COCOTB_MEM_CONFIG", "ddr")
    passed = {"nodeid": "test_program[hello_world]", "outcome": "passed"}
    allowed = {"nodeid": "test_program[ecc_scrub_test]", "outcome": "skipped"}
    other = {"nodeid": "test_program[coremark]", "outcome": "skipped"}
    nodes = [passed["nodeid"], allowed["nodeid"]]
    ci_parallel.check_completions("cocotb", nodes, [passed, allowed], None)
    with pytest.raises(ValueError, match="unexpected Cocotb skips"):
        ci_parallel.check_completions(
            "cocotb", nodes + [other["nodeid"]], [passed, allowed, other], None
        )


@pytest.mark.parametrize("collected", [[], ["a", "b"], ["a", "a"]])
def test_worker_rejects_a_different_collection(
    tmp_path: Path, collected: list[str]
) -> None:
    """Workers reject missing, extra and duplicate items before claiming a task."""
    (tmp_path / "nodes.json").write_text(json.dumps(["a"]))
    plugin = ci_parallel_worker._ParallelWorkerPlugin(tmp_path, "0")
    session = SimpleNamespace(
        testsfailed=0,
        config=SimpleNamespace(option=SimpleNamespace(collectonly=False)),
        items=[SimpleNamespace(nodeid=node) for node in collected],
    )
    with pytest.raises(pytest.UsageError, match="worker collection differs"):
        plugin.pytest_runtestloop(session)


@pytest.mark.parametrize("workers", [1, 2])
def test_cocotb_seeds_lookup_before_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workers: int
) -> None:
    """A lone worker and a pool see both reused models and lazy misses."""
    import ci_sim_models

    def seed(directory: Path) -> set[str]:
        (directory / "warm").mkdir()
        (directory / "warm" / "ready").touch()
        return {"warm", "cold"}

    monkeypatch.setenv("FROST_SIM_MODELS", "1")
    monkeypatch.setattr(ci_sim_models, "seed_local_models", seed)
    monkeypatch.setattr(
        ci_parallel, "_local_model_stats", lambda names, env: ({"same"}, 1)
    )
    suite = tmp_path / "test_slots.py"
    suite.write_text(
        "import os, pytest\n"
        "from pathlib import Path\n"
        "@pytest.mark.parametrize('name', ['a', 'b'])\n"
        "def test_case(name):\n"
        "    assert os.environ['FROST_COCOTB_LOCAL_SHARED_KEYS'] == 'cold,same,warm'\n"
        "    root = Path(os.environ['FROST_COCOTB_LOCAL_CACHE'])\n"
        "    assert (root / 'warm' / 'ready').is_file()\n"
        "    assert not (root / 'cold').exists()\n"
    )
    assert (
        ci_parallel.run_pytest_parallel("cocotb", workers, ["pytest", str(suite)]) == 0
    )


def _local_cache_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> list[str]:
    import ci_sim_models
    from ci_sim_plan import config_for
    from test_run_cocotb import TEST_REGISTRY

    names = ["hello_world", "debug_fatal_stop", "debug_fatal_stop_with_engine"][:count]
    env = {"FROST_COVERAGE": "1", "FROST_RANDOM_START": "1", "FROST_SIM_CXX": "clang++"}
    configs = [config_for(TEST_REGISTRY[name], env) for name in names]
    by_key = {ci_sim_models.group(c): c for c in configs}
    keys = sorted(by_key)
    lookup = [dict(key=k, config=by_key[k]) for k in keys]
    assert len(keys) == count
    monkeypatch.setenv("FROST_SIM_MODELS", "1")
    monkeypatch.delenv("FROST_LOCAL_SIM_MODEL_CACHE", raising=False)
    monkeypatch.setattr(ci_sim_models, "STORE", tmp_path / "store")
    ci_sim_models.receive(dict(shared=[], local=keys, lookup=lookup))
    return keys


def _check_cold_worker(tmp_path: Path, worker_fails: bool) -> None:
    suite = tmp_path / "test_due.py"
    suite.write_text(
        "import os, pytest\n"
        "from pathlib import Path\n"
        "@pytest.mark.parametrize('name', ['hello_world'])\n"
        "def test_program(name):\n"
        "    assert os.environ['FROST_PARALLEL_WORKER_ID'] == '0'\n"
        "    assert not os.environ['FROST_COCOTB_LOCAL_SHARED_KEYS']\n"
        "    root = Path(os.environ['FROST_COCOTB_LOCAL_CACHE'])\n"
        "    assert not list(root.glob('*/ready'))\n"
        "    assert not list(root.glob('*.miss'))\n"
        f"    Path({str(tmp_path / 'ran')!r}).write_text(name)\n"
        f"    assert {not worker_fails}\n"
    )
    report = tmp_path / "report.json"
    rc = ci_parallel.run_pytest_parallel(
        "cocotb", 1, ["pytest", str(suite)], report_json=str(report)
    )
    assert rc == int(worker_fails)
    assert (tmp_path / "ran").read_text() == "hello_world"
    result = json.loads(report.read_text())
    assert result["workers"] == 1 and not result["missing"]
    (task,) = result["tasks"]
    assert task["worker"] == "0"
    assert task["nodeid"].endswith("test_due.py::test_program[hello_world]")
    assert task["outcome"] == ("failed" if worker_fails else "passed")


@pytest.mark.parametrize(
    "failure",
    [
        "truncated",
        "unexpected",
        "worker",
        "truncated-reporting",
        "unexpected-reporting",
        "hits-directory",
        "summary-directory",
    ],
)
def test_local_cache_failure_runs_due_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    """A corrupt plan cannot stop fan-out or hide a failing worker."""
    import ci_sim_models

    keys = _local_cache_selection(
        tmp_path, monkeypatch, 3 if failure == "summary-directory" else 1
    )
    expected = "JSONDecodeError"
    if failure.endswith("-directory"):
        expected = "local-hits.json"
        monkeypatch.setenv("LOCAL_TOOLS_ID", "image")
        monkeypatch.setenv("VERILATOR_VERSION", "5.054")
        monkeypatch.setattr(
            ci_sim_models.subprocess, "check_output", lambda *a, **kw: "Verilator 5.054"
        )
        ci_sim_models.action_slots("restore")
        # An absent summary permits lazy exports for every eligible model.
        control = tmp_path / "control"
        control.mkdir()
        assert ci_sim_models.seed_local_models(control) == set(keys)
        assert {p.stem for p in control.glob("*.miss")} == set(keys)
        (ci_sim_models.STORE / "local-hits.json").mkdir()
        if failure == "summary-directory":
            monkeypatch.setenv("START", "0")
            with pytest.raises(IsADirectoryError):
                ci_sim_models.action_summary("restore")
        capsys.readouterr()
    else:
        (ci_sim_models.STORE / "local-cache.json").write_text("{")
    if failure.startswith("unexpected"):
        expected = "RuntimeError"

        def interrupt_seed(directory: Path) -> set[str]:
            key = keys[0]
            (directory / key).mkdir()
            (directory / key / "ready").touch()
            (directory / f"{key}.miss").touch()
            raise RuntimeError("interrupted seed")

        monkeypatch.setattr(ci_sim_models, "seed_local_models", interrupt_seed)

    diagnostics = []
    if failure.endswith("-reporting"):

        def broken_sink(event: str, **fields: Any) -> None:
            diagnostics.append((event, fields))
            raise OSError("cache reporting sink unavailable")

        monkeypatch.setattr(ci_sim_models, "cache_event", broken_sink)

    worker_fails = failure in {"worker", "hits-directory", "unexpected-reporting"}
    _check_cold_worker(tmp_path, worker_fails)
    log = capsys.readouterr().out
    if failure.endswith("-reporting"):
        ((event, fields),) = diagnostics
        assert event == "local_model_restore" and fields["rejects"] == 1
        assert expected in fields["error"]
    else:
        assert log.count('"rejects": 1') == 1
        assert expected in log


def _local_cache_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> tuple[list[str], list[str], Path]:
    """Plan real registry models with a small, manifest-backed build."""
    import ci_sim_models as models

    for name in (
        "tests/Makefile",
        "hw/sim/fix_verilator_mtask_ids.py",
        "hw/rtl/core.sv",
        "verif/cocotb_tests/debug_fatal_stop.vlt",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    monkeypatch.setattr(models, "ROOT", tmp_path)
    monkeypatch.setattr(models, "TESTS", tmp_path / "tests")
    monkeypatch.setenv("LOCAL_TOOLS_ID", "image")
    monkeypatch.setenv("VERILATOR_VERSION", "5.054")
    monkeypatch.setattr(
        models.subprocess, "check_output", lambda *a, **kw: "Verilator 5.054"
    )
    monkeypatch.setattr(models, "scope", lambda: ["run", "sha"])
    keys = _local_cache_selection(tmp_path, monkeypatch, count)
    models.action_slots("restore")
    slots = json.loads((models.STORE / "local-cache.json").read_text())["keys"]
    first = models.local_lookup(models.selection(models.STORE / "selection.json"))[0]
    extra = first["config"]["FROST_VERILATOR_EXTRA_ARGS"].split()
    build = tmp_path / "build"
    build.mkdir()
    # Match a worker export with coverage and random startup enabled.
    source = "/workspace/hw/rtl/core.sv"
    args = [
        "-cc",
        "--exe",
        "-Mdir",
        "/workspace/.ci-cocotb-w1-123_456/sim_build",
        "--top-module",
        "frost",
        "--assert",
        "-j",
        "4",
        "+define+FROST_DDR_SOC",
        "+define+FROST_SIM_ASSERTIONS",
        "+define+FROST_RUNTIME_DDR",
        "+define+FROST_NO_RETIRE_TRACE",
        "-fico-change-detect",
        "-fno-split",
        "--x-assign",
        "unique",
        "--x-initial",
        "unique",
        "--x-initial-edge",
        "+define+FROST_RANDOM_START",
        "--coverage-line",
        "--coverage-user",
        "--coverage-branch",
        "+define+FROST_COVERAGE",
        "-GMEM_SIZE_BYTES=262144",
        "-GENABLE_CACHED_TIER=1",
        "-GDDR_MODEL_BYTES=67108864",
        "-GDDR_MODEL_LATENCY=80",
        "-GSIM_FAST_MAINT=1",
        "-GMEMORY_LINK_STAGES=0",
        "-GMISALIGNED_HW=1",
        *extra,
        source,
        "/usr/local/lib/python3.14/site-packages/cocotb/share/lib/verilator/verilator.cpp",
    ]
    command = models.compile_command(
        ["/usr/local/bin/verilator", *args], "CXX=clang++ LINK=clang++"
    )
    monkeypatch.setattr(models, "expected_command", lambda config: command)
    (build / "Vtop").write_bytes(b"\x7fELF\x02\x01" + bytes(58))
    (build / "Vtop__verFiles.dat").write_text(
        f'C "{" ".join(args)}"\nS 1 2 3 4 5 6 "hash" "{source}"\n'
    )
    (build / "command.json").write_text(json.dumps(command))
    return keys, slots, build


def _damage_marker(path: Path, damage: str, target: Path, contents: bytes) -> None:
    if damage == "directory":
        path.mkdir()
    elif damage == "fifo":
        os.mkfifo(path)
    else:
        if damage == "symlink":
            target.write_bytes(contents)
        path.symlink_to(target)


@pytest.mark.parametrize("count", [1, 3])
@pytest.mark.parametrize("marker", ["miss", "save"])
@pytest.mark.parametrize("damage", ["directory", "symlink", "dangling", "fifo"])
def test_local_cache_marker_damage_discards_seed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    count: int,
    marker: str,
    damage: str,
) -> None:
    """Damage in the last cold slot must also discard a warm hit and sibling miss."""
    import ci_sim_models as models

    keys, slots, build = _local_cache_plan(tmp_path, monkeypatch, count)
    if count == 3:
        selection = models.selection(models.STORE / "selection.json")
        first = models.local_lookup(selection)[0]
        models.export_model(build, build / keys[0])
        models.save_cached_bundle(
            [first], build, tmp_path / "sim-model-cache" / slots[0], "image", slots[0]
        )
    monkeypatch.setenv("START", "0")
    for i in range(models.CACHE_SLOTS):
        monkeypatch.setenv(f"HIT_{i}", "true" if count == 3 and i == 0 else "")
    models.action_summary("restore")
    control = tmp_path / "control"
    control.mkdir()
    assert models.seed_local_models(control) == set(keys)
    warm = set(keys[:1]) if count == 3 else set()
    assert {p.parent.name for p in control.glob("*/ready")} == warm
    assert {p.stem for p in control.glob("*.miss")} == set(keys) - warm
    capsys.readouterr()

    target = tmp_path / "target"
    miss = f"{keys[-1]}.miss"
    save = f"{slots[-1]}.save"
    contents = (control / miss).read_bytes() if marker == "miss" else b""
    seed = models.seed_local_models

    def damaged_seed(directory: Path) -> set[str]:
        path = directory / miss if marker == "miss" else models.STORE / save
        _damage_marker(path, damage, target, contents)
        return seed(directory)

    monkeypatch.setattr(models, "seed_local_models", damaged_seed)
    _check_cold_worker(tmp_path, worker_fails=count == 1)
    log = capsys.readouterr().out
    assert log.count('"rejects": 1') == 1
    assert (miss if marker == "miss" else save) in log
    assert "Restored cached Verilator bundle" not in log
    if damage == "symlink":
        assert target.read_bytes() == contents
    else:
        assert not target.exists()


@pytest.mark.parametrize("damage", ["directory", "symlink", "dangling", "fifo"])
def test_local_save_plan_is_atomic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    damage: str,
) -> None:
    """A late marker failure must not expose even the first completed save."""
    import ci_sim_models as models

    keys, slots, build = _local_cache_plan(tmp_path, monkeypatch, 3)
    cold = tmp_path / "cold"
    cold.mkdir()
    assert models.seed_local_models(cold) == set(keys)
    assert {p.stem for p in cold.glob("*.miss")} == set(keys)
    models.publish_local_model(build, cold, keys[1])
    assert (models.STORE / f"{slots[1]}.save").is_file()
    models.action_slots("save")
    assert "save_1=true" in capsys.readouterr().out.splitlines()

    target = tmp_path / "target"
    marker = models.STORE / f"{slots[2]}.save"
    _damage_marker(marker, damage, target, b"")
    models.publish_local_model(build, cold, keys[2])
    assert (cold / keys[2] / "ready").is_file()
    assert (cold / keys[2] / "Vtop").read_bytes() == (build / "Vtop").read_bytes()
    assert '"rejects": 1' in capsys.readouterr().out
    with pytest.raises((IsADirectoryError, ValueError), match=marker.name):
        models.action_slots("save")
    assert capsys.readouterr().out == ""
    assert not (tmp_path / "sim-model-cache" / slots[2]).exists()
    if damage == "symlink":
        assert target.read_bytes() == b""
    else:
        assert not target.exists()
