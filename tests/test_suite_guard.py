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

"""Check that suites from a submodule fail without their checkout or without tests."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

import suite_guard
import test_arch_compliance
import test_riscv_tests
import test_riscv_torture


def _run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    module: object,
    *arguments: str,
) -> tuple[int, str]:
    monkeypatch.setattr(sys, "argv", ["suite", *arguments])
    status: int = module.main()  # type: ignore[attr-defined]
    return status, capsys.readouterr().out


def test_suite_guard_messages() -> None:
    """A message names the problem, and nothing is reported for a good run."""
    assert suite_guard.no_tests_ran("x", 1, 0) is None
    assert suite_guard.no_tests_ran("x", 0, 2) is None
    assert "no x test ran" in str(suite_guard.no_tests_ran("x", 0, 0))
    assert suite_guard.missing_checkout("x", Path(__file__)) is None
    assert "checkout is missing" in str(
        suite_guard.missing_checkout("x", Path("/nonexistent/x"))
    )


def test_arch_tests_fail_without_the_submodule_or_without_tests(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """The architecture suite no longer returns success for zero tests."""
    arguments = ("--extensions", "I", "--mem-config", "bram")
    monkeypatch.setattr(test_arch_compliance, "SUITE_ROOT", tmp_path / "absent")
    status, output = _run(monkeypatch, capsys, test_arch_compliance, *arguments)
    assert status == 1 and "checkout is missing" in output
    status, output = _run(
        monkeypatch, capsys, test_arch_compliance, "--test", "x/I/src/a.S"
    )
    assert status == 1 and "checkout is missing" in output
    (tmp_path / "present").mkdir()
    monkeypatch.setattr(test_arch_compliance, "SUITE_ROOT", tmp_path / "present")
    status, output = _run(monkeypatch, capsys, test_arch_compliance, *arguments)
    assert status == 1 and "no riscv-arch-test test ran" in output


def test_riscv_tests_fail_without_the_submodule_or_without_tests(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """The ISA and benchmark modes fail on a missing checkout or an empty suite."""
    suite = tmp_path / "riscv-tests"
    monkeypatch.setattr(test_riscv_tests, "RISCV_TESTS_DIR", suite)
    monkeypatch.setattr(test_riscv_tests, "ISA_DIR", suite / "isa")
    monkeypatch.setattr(test_riscv_tests, "BENCH_DIR", suite / "benchmarks")
    modes = (
        ("--suites", "rv64ui", "--mem-config", "bram"),
        ("--benchmarks", "median", "--mem-config", "bram"),
    )
    for arguments in modes:
        status, output = _run(monkeypatch, capsys, test_riscv_tests, *arguments)
        assert status == 1 and "checkout is missing" in output, arguments
    (suite / "isa").mkdir(parents=True)
    (suite / "benchmarks").mkdir()
    (suite / "env").mkdir()
    (suite / "env/encoding.h").write_text("")
    status, output = _run(monkeypatch, capsys, test_riscv_tests, *modes[0])
    assert status == 1 and "no riscv-tests test ran" in output
    monkeypatch.setattr(test_riscv_tests, "run_benchmark_tests", lambda *a, **k: [])
    status, output = _run(monkeypatch, capsys, test_riscv_tests, *modes[1])
    assert status == 1 and "no riscv-tests benchmark test ran" in output


def test_torture_fails_without_the_submodule_or_without_tests(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """The torture run needs the riscv-tests headers and at least one test."""
    header = tmp_path / "env/encoding.h"
    monkeypatch.setattr(test_riscv_torture, "ENV_HEADER", header)
    monkeypatch.setattr(test_riscv_torture, "TORTURE_TESTS_DIR", tmp_path / "tests")
    arguments = ("--all", "--mem-config", "bram")
    status, output = _run(monkeypatch, capsys, test_riscv_torture, *arguments)
    assert status == 1 and "checkout is missing" in output
    header.parent.mkdir()
    header.write_text("")
    (tmp_path / "tests").mkdir()
    status, output = _run(monkeypatch, capsys, test_riscv_torture, *arguments)
    assert status == 1 and "no riscv-torture test ran" in output


def test_populated_sibling_cannot_mask_missing_suite(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """The CLI checks every requested extension, suite and benchmark separately."""
    monkeypatch.setattr(suite_guard, "missing_checkout", lambda *args: None)
    monkeypatch.setattr(test_arch_compliance, "SUITE_ROOT", tmp_path)
    monkeypatch.setattr(
        test_arch_compliance,
        "run_extension_tests",
        lambda ext, **kw: (
            [test_arch_compliance.TestResult("add", ext, "PASS")] if ext == "I" else []
        ),
    )
    status, out = _run(
        monkeypatch, capsys, test_arch_compliance, "--extensions", "I", "CMO"
    )
    assert status == 1 and "no riscv-arch-test test ran for CMO" in out
    monkeypatch.setattr(
        test_riscv_tests,
        "run_suite_tests",
        lambda suite, *args, **kw: (
            [test_riscv_tests.TestResult("add", suite, "PASS")]
            if suite == "rv64ui"
            else []
        ),
    )
    status, out = _run(
        monkeypatch, capsys, test_riscv_tests, "--suites", "rv64ui", "rv64uc"
    )
    assert status == 1 and "no riscv-tests test ran for suite rv64uc" in out
    monkeypatch.setattr(
        test_riscv_tests,
        "run_benchmark_tests",
        lambda *args: [test_riscv_tests.TestResult("median", "benchmarks", "PASS")],
    )
    status, out = _run(
        monkeypatch, capsys, test_riscv_tests, "--benchmarks", "median", "spmv"
    )
    assert status == 1 and "spmv" in out
