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
