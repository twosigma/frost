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

import importlib.util
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import ci_parallel


def _load_crypto_irq_watch() -> Any:
    path = (
        Path(__file__).resolve().parents[1]
        / "verif/cocotb_tests/vector/crypto_irq_watch.py"
    )
    spec = importlib.util.spec_from_file_location("crypto_irq_watch_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.CryptoIrqWatch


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


def test_parallel_formal_runner_executes_all_nodes_and_propagates_failure(
    tmp_path: Path,
) -> None:
    """Every collected node runs once across workers, and any failure returns non-zero."""
    suite = tmp_path / "test_sample_par.py"
    suite.write_text(
        "import os\n"
        "import time\n"
        "import pytest\n\n"
        "@pytest.mark.parametrize('idx', [0, 1, 2, 3, 4, 5])\n"
        "def test_case(idx: int) -> None:\n"
        "    time.sleep(0.05)\n"
        "    if idx == int(os.environ.get('FAIL_IDX', '-1')):\n"
        "        assert False, 'injected failure'\n"
    )
    report = tmp_path / "report.json"
    rc = ci_parallel.main(
        [
            "formal",
            "--workers",
            "3",
            "--report-json",
            str(report),
            "--",
            "pytest",
            str(suite),
            "-v",
        ]
    )
    assert rc == 0
    data = json.loads(report.read_text())
    assert data["workers"] == 3
    assert len(data["tasks"]) == 6
    assert data["missing"] == []
    assert all(task["outcome"] == "passed" for task in data["tasks"])
    assert len({task["worker"] for task in data["tasks"]}) >= 2

    fail_report = tmp_path / "fail_report.json"
    monkey = pytest.MonkeyPatch()
    monkey.setenv("FAIL_IDX", "3")
    try:
        fail_rc = ci_parallel.main(
            [
                "formal",
                "--workers",
                "3",
                "--report-json",
                str(fail_report),
                "--",
                "pytest",
                str(suite),
                "-v",
            ]
        )
    finally:
        monkey.undo()
    assert fail_rc != 0
    fail_data = json.loads(fail_report.read_text())
    outcomes = {
        task["nodeid"].rsplit("[", 1)[-1][:-1]: task["outcome"]
        for task in fail_data["tasks"]
    }
    assert outcomes["3"] == "failed"
    assert sum(v == "passed" for v in outcomes.values()) == 5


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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker-thread exception kills the child, records an error, and exits non-zero."""

    def explode(stream: Any, _prefix: str, _lock: threading.Lock) -> None:
        stream.close()
        raise RuntimeError("injected stream boom")

    monkeypatch.setattr(ci_parallel, "_stream_pipe", explode)
    report = tmp_path / "worker_exc.json"
    started = time.monotonic()
    rc = ci_parallel.main(
        [
            "commands",
            "--workers",
            "2",
            "--report-json",
            str(report),
            "--",
            "sleep 30",
            "sleep 30",
        ]
    )
    elapsed = time.monotonic() - started
    assert rc == 1
    assert elapsed < 10.0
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


def test_cocotb_names_mode_handles_non_utf8_and_worker_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cocotb-names decodes non-UTF-8 output cleanly and records worker exceptions."""
    fake_tests = tmp_path / "fake_tests"
    fake_tests.mkdir()
    (fake_tests / "test_run_cocotb.py").write_text(
        "import sys, time\n"
        "name = sys.argv[1]\n"
        "if name == 'bad_bytes':\n"
        "    sys.stdout.buffer.write(b'bad\\xff\\n')\n"
        "    sys.stdout.buffer.flush()\n"
        "    sys.exit(3)\n"
        "if name == 'slow_case':\n"
        "    time.sleep(30)\n"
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
            "good_case",
            "bad_bytes",
        ]
    )
    assert rc == 1
    data = json.loads(report.read_text())
    assert data["missing"] == []
    outcomes = {task["nodeid"]: task["outcome"] for task in data["tasks"]}
    assert outcomes == {"good_case": "passed", "bad_bytes": "failed"}

    def explode(stream: Any, _prefix: str, _lock: threading.Lock) -> None:
        stream.close()
        raise RuntimeError("cocotb worker boom")

    monkeypatch.setattr(ci_parallel, "_stream_pipe", explode)
    exc_report = tmp_path / "names_exc.json"
    started = time.monotonic()
    exc_rc = ci_parallel.main(
        [
            "cocotb-names",
            "--workers",
            "1",
            "--report-json",
            str(exc_report),
            "--",
            "slow_case",
        ]
    )
    assert exc_rc == 1
    assert time.monotonic() - started < 10.0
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
    watch_cls = _load_crypto_irq_watch()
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
            "case_a",
            "case_b",
            "case_c",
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
