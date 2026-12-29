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

"""Tests for the CoreMark sweep's report parsing, archiving, and link orders."""

import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

import scripts.coremark_sweep as coremark_sweep
from scripts.coremark_sweep import SOURCES, link_orders, parse_reports
from sw.apps.coremark_report import (
    CRCS,
    VALIDATION_LINE,
    parse_coremark_simulation_reports,
)


def report(
    seed_set: str = "performance",
    *,
    ticks: int = 285189,
    clock_hz: int = 10000,
    iterations: int = 1,
    auto_iterations: bool = False,
) -> str:
    """Build a passing FROST CoreMark UART report for the seed set."""
    seed, listing, matrix, state = CRCS[seed_set]
    return (
        f"Baremetal Coremark {0 if auto_iterations else iterations} iterations, "
        f"assuming {clock_hz} Hz FPGA clock.\n"
        f"2K {seed_set} run parameters for coremark.\n"
        f"CoreMark Size    : 666\nTotal ticks : {ticks}\nIterations : {iterations}\n"
        "Compiler version : GCC 15.3.0\nCompiler flags : -O3\n"
        "Memory location : STACK\n"
        f"seedcrc : 0x{seed}\n[0]crclist : 0x{listing}\n"
        f"[0]crcmatrix : 0x{matrix}\n[0]crcstate : 0x{state}\n"
        f"[0]crcfinal : 0x{listing}\n"
        f"{VALIDATION_LINE}\n"
        f"Total 64-bit ticks : {ticks}\n<<PASS>>\n"
    )


def invalid_native_reports(log: str) -> dict[str, str]:
    """Mutate the startup and verdict lines in a native or demo UART fixture."""
    startup = next(
        line
        for line in log.splitlines(keepends=True)
        if line.startswith("Baremetal Coremark ")
    )
    newline = "\r\n" if startup.endswith("\r\n") else "\n"
    validation = VALIDATION_LINE + newline
    mismatched = startup.replace(" iterations", "0 iterations")
    return {
        "validation_after_pass": log.replace(validation, "", 1) + validation,
        "missing_startup": log.replace(startup, "", 1),
        "mismatched_startup_iterations": log.replace(startup, mismatched, 1),
        "wrong_startup_clock": log.replace(
            startup, startup.replace("10000 Hz", "20000 Hz"), 1
        ),
        "duplicate_startup": log.replace(startup, startup * 2, 1),
        "mismatched_second_startup": log.replace(startup, startup + mismatched, 1),
        "fake_leading_startup": startup
        + log.replace(startup, startup.replace("Baremetal ", "Baremetal  "), 1),
    }


@pytest.mark.parametrize("seed_set", CRCS)
def test_reports_preserve_run_order_and_disclaim_official_length(seed_set: str) -> None:
    """Each report gets its own record, in log order, and none is official length."""
    log = report(seed_set) + report(seed_set).replace("285189", "284100")
    result = parse_reports(log, seed_set, 2)
    assert [run["ticks"] for run in result] == [285189, 284100]
    assert all(not run["official_length"] for run in result)


@pytest.mark.parametrize(
    "log,seeds,runs",
    [
        ("", "performance", 1),
        (report(), "performance", 2),
        (report("validation"), "performance", 1),
        (report().replace("0x1fd7", "0x0000"), "performance", 1),
        (report().replace(VALIDATION_LINE, ""), "performance", 1),
        (report().replace("reporting rules.", "reporting rulez."), "performance", 1),
        (report().replace("<<PASS>>", "Errors detected\n<<PASS>>"), "performance", 1),
        (report().replace("285189", "285189?"), "performance", 1),
        (report() + "seedcrc : 0x18f2\n", "performance", 1),
        (report().replace("Iterations : 1", "Iterations : 0"), "performance", 1),
        (report().replace("285189", "0"), "performance", 1),
    ],
)
def test_reject_bad_measurements(log: str, seeds: str, runs: int) -> None:
    """Reject missing reports, wrong CRCs, no validation line, and zero counts."""
    with pytest.raises(ValueError):
        parse_reports(log, seeds, runs)


@pytest.mark.parametrize("seed_set", CRCS)
def test_cocotb_checker_accepts_validated_single_iteration(seed_set: str) -> None:
    """The cocotb checker accepts one complete report for the selected seed set."""
    (measured,) = parse_coremark_simulation_reports(report(seed_set), seed_set=seed_set)
    assert measured.seed_set == seed_set
    assert measured.iterations == 1


@pytest.mark.parametrize(
    "log,reason",
    [
        pytest.param(
            report().replace("reporting rules.", "reporting rulez."),
            "validation success line missing or corrupt",
            id="corrupt-validation",
        ),
        pytest.param(
            report().replace(VALIDATION_LINE, "Errors detected"),
            "did not finish successfully",
            id="upstream-failure",
        ),
        pytest.param(
            report("validation"), "unexpected CoreMark CRCs", id="wrong-seeds"
        ),
        pytest.param(
            report(iterations=2),
            "expected one simulated iteration",
            id="two-iterations",
        ),
    ],
)
def test_cocotb_checker_rejects_invalid_runs_with_pass_marker(
    log: str, reason: str
) -> None:
    """A port pass marker alone cannot make the cocotb check pass."""
    assert "<<PASS>>" in log
    with pytest.raises(ValueError, match=reason):
        parse_coremark_simulation_reports(log, seed_set="performance")


def test_ensemble_is_deterministic_and_contains_all_sources() -> None:
    """Link orders are distinct, with the natural order first."""
    orders = link_orders(120)
    assert orders == link_orders(120)
    assert orders[0] == SOURCES
    assert len(set(orders)) == 120
    assert all(set(order) == set(SOURCES) for order in orders)


def _setup_fake_sweep_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    benchmark = repo / "sw/apps/coremark/coremark"
    benchmark.mkdir(parents=True)
    for source in SOURCES:
        (benchmark / f"{source}.c").write_text(f"/* {source} */\n")
    (benchmark / "coremark.md5").write_text("md5\n")
    return repo


def test_sweep_pins_recorded_docker_image_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every configuration in a sweep must run in the recorded Docker image ID."""
    repo = _setup_fake_sweep_repo(tmp_path)
    out = tmp_path / "out"
    image_id = "sha256:" + "a" * 64
    seen_commands: list[list[str]] = []

    monkeypatch.setattr(coremark_sweep, "ROOT", repo)

    def fake_capture(*command: str) -> str:
        if command[:3] == ("docker", "image", "inspect"):
            return image_id
        if command[:2] == ("git", "rev-parse"):
            return "deadbeef"
        if command[:2] == ("git", "ls-tree"):
            return "160000 commit feedface\tsw/apps/coremark/coremark"
        if command[:2] == ("git", "ls-files"):
            return ""
        raise AssertionError(f"unexpected capture command: {command}")

    def fake_check_output(command: list[str], **_kwargs: Any) -> bytes:
        if command[:2] == ["git", "ls-files"]:
            return b""
        raise AssertionError(f"unexpected check_output command: {command}")

    def fake_run(command: list[str], *, stdout: Any, **_kwargs: Any) -> SimpleNamespace:
        if command[:2] == ["git", "diff"]:
            return SimpleNamespace(returncode=0)
        seen_commands.append(list(command))
        stdout.write(report("performance"))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(coremark_sweep, "capture", fake_capture)
    monkeypatch.setattr(subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(subprocess, "run", fake_run)

    rc = coremark_sweep.main(
        [
            "--output",
            str(out),
            "--orders",
            "1",
            "--compressed",
            "0",
            "1",
            "--memory",
            "bram",
            "--seeds",
            "performance",
            "--pgo",
            "0",
        ]
    )
    assert rc == 0
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["docker_image"] == image_id
    assert len(seen_commands) == 2
    for command in seen_commands:
        assert command[:4] == [
            str(repo / "scripts/frost.py"),
            "--image",
            image_id,
            "run",
        ]


def test_sweep_handles_quoted_untracked_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Quoted untracked files and raw-byte profile names work even with --pgo 0."""
    repo = _setup_fake_sweep_repo(tmp_path)
    out = tmp_path / "out"
    git_env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "init", "-q"], cwd=repo, env=git_env, check=True)
    subprocess.run(
        ["git", "config", "user.name", "Test"], cwd=repo, env=git_env, check=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo,
        env=git_env,
        check=True,
    )
    subprocess.run(["git", "add", "."], cwd=repo, env=git_env, check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "init"], cwd=repo, env=git_env, check=True
    )

    quoted_name = "tab\tinput.h"
    untracked = repo / quoted_name
    untracked.write_text("v1\n")
    raw_gcda_name = os.fsdecode(b"sw.elf-\xff.gcda")
    raw_gcda = repo / "sw/apps/coremark" / raw_gcda_name
    raw_gcda.write_bytes(b"gcda-v1")

    monkeypatch.setattr(coremark_sweep, "ROOT", repo)
    first_digest = coremark_sweep.fingerprint()
    untracked.write_text("v2\n")
    second_digest = coremark_sweep.fingerprint()
    assert second_digest != first_digest

    real_capture = coremark_sweep.capture
    real_run = subprocess.run
    image_id = "sha256:" + "b" * 64

    def fake_capture(*command: str) -> str:
        if command[:3] == ("docker", "image", "inspect"):
            return image_id
        return real_capture(*command)

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        if command and command[0] == str(repo / "scripts/frost.py"):
            kwargs["stdout"].write(report("performance"))
            return SimpleNamespace(returncode=0)
        return real_run(command, **kwargs)

    monkeypatch.setattr(coremark_sweep, "capture", fake_capture)
    monkeypatch.setattr(subprocess, "run", fake_run)

    rc = coremark_sweep.main(
        [
            "--output",
            str(out),
            "--orders",
            "1",
            "--compressed",
            "0",
            "--memory",
            "bram",
            "--seeds",
            "performance",
            "--pgo",
            "0",
        ]
    )
    assert rc == 0
    assert (out / "untracked" / quoted_name).read_text() == "v2\n"
    assert (
        out / "untracked" / "sw/apps/coremark" / raw_gcda_name
    ).read_bytes() == b"gcda-v1"
