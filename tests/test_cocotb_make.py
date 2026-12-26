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

"""Exercise the real cocotb make rules with a tiny simulator stand-in."""

import os
from pathlib import Path
import subprocess
import sys

import pytest


def test_parallel_make_runs_simulator_with_existing_results(tmp_path: Path) -> None:
    """Every make invocation must execute the simulator, even with a prior XML."""
    root = Path(__file__).resolve().parents[1]
    build = tmp_path / "sim_build"
    build.mkdir()
    # Prebuilt stand-in avoids compiling RTL in the fast Python suite. Its
    # report follows cocotb's XML contract, so the real result checker runs.
    (build / "Vtop.mk").touch()
    simulator = build / "Vtop"
    simulator.write_text(
        f"#!{sys.executable}\n"
        "from pathlib import Path\n"
        "import os\n"
        "with Path('invocations').open('a') as log:\n"
        "    log.write('simulate\\n')\n"
        "Path(os.environ['COCOTB_RESULTS_FILE']).write_text(\n"
        "    '<testsuites><testsuite><testcase name=\"stand_in\" '"
        "'classname=\"make_test\"/></testsuite></testsuites>')\n"
    )
    simulator.chmod(0o755)
    command = [
        "make",
        "--no-print-directory",
        "-j8",
        "-f",
        str(root / "tests/Makefile"),
        f"ROOT={root}",
        "TOPLEVEL=cdb_arbiter",
        f"SIM_BUILD={build}",
        f"COCOTB_RESULTS_FILE={tmp_path / 'results.xml'}",
        "sim",
    ]
    for expected_runs in (1, 2, 3):
        result = subprocess.run(
            command, cwd=tmp_path, capture_output=True, text=True, timeout=30
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "invocations").read_text().splitlines() == [
            "simulate"
        ] * expected_runs


def _make_command(root: Path, build: Path, top: str = "cdb_arbiter") -> list[str]:
    """Return a make command for a bench of ``top``, built in ``build``."""
    return [
        "make",
        "--no-print-directory",
        "-f",
        str(root / "tests/Makefile"),
        f"ROOT={root}",
        f"TOPLEVEL={top}",
        f"SIM_BUILD={build}",
        "NUMBER_OF_CPU_CORES=3",
    ]


def _dry_run(command: list[str], cwd: Path) -> str:
    """Return the commands make would run."""
    result = subprocess.run(
        [*command, "-n"], cwd=cwd, capture_output=True, text=True, timeout=30
    )
    return result.stdout


def test_model_compiles_with_parallel_jobs(tmp_path: Path) -> None:
    """The Verilated model's C++ compiles with NUMBER_OF_CPU_CORES jobs."""
    root = Path(__file__).resolve().parents[1]
    build = tmp_path / "sim_build"
    build.mkdir()
    (build / "Vtop.mk").write_text("all:\n\t@true\n")
    output = _dry_run([*_make_command(root, build), f"{build}/Vtop"], tmp_path)
    # The compiler arguments come between the job count and the makefile.
    compile_line = next(
        line for line in output.splitlines() if line.endswith("-f Vtop.mk")
    )
    assert f"-C {build} -j3 " in compile_line


def _verilator_for(top: str, tmp_path: Path) -> Path | str:
    """Return a Verilator that can build ``top``.

    A selective frost build needs Verilator 5.052 or newer. Hosts with an
    older one use a stand-in, since these tests compile nothing.
    """
    probe = subprocess.run(
        ["verilator", "-E", "-fico-change-detect", "/dev/null"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
    )
    if top != "frost" or probe.returncode == 0:
        return "verilator"
    stub = tmp_path / "verilator_stub" / "verilator"
    stub.parent.mkdir()
    stub.write_text("#!/bin/sh\necho Verilator 5.054\n")
    stub.chmod(0o755)
    return stub


@pytest.mark.parametrize("top", ["cdb_arbiter", "frost"])
def test_coverage_switches_reach_verilator_and_the_simulator(
    tmp_path: Path, top: str
) -> None:
    """FROST_COVERAGE flags the Verilator build and names the simulator's file.

    Line, branch and user coverage keeps the selective visibility of frost,
    toggle coverage exposes every signal, and the benches see which one ran.
    """
    root = Path(__file__).resolve().parents[1]
    build = tmp_path / "sim_build"
    build.mkdir()
    verilator = _verilator_for(top, tmp_path)
    make = _make_command(root, build, top)
    if isinstance(verilator, Path):
        make.append(f"VERILATOR_BIN_DIR={verilator.parent}")
    selective = top == "frost"

    def verilator_command(*arguments: str) -> str:
        output = _dry_run([*make, *arguments, f"{build}/Vtop.mk"], tmp_path)
        return next(line for line in output.splitlines() if " -cc --exe " in line)

    plain = verilator_command()
    assert "--coverage" not in plain and "FROST_COVERAGE" not in plain
    assert ("--public-flat-rw" in plain) != selective
    with_coverage = verilator_command("FROST_COVERAGE=1")
    assert "--coverage-line --coverage-user +define+FROST_COVERAGE" in with_coverage
    assert ("--public-flat-rw" in with_coverage) != selective
    assert ("frost_cocotb_visibility.vlt" in with_coverage) == selective
    branch_option = subprocess.run(
        [verilator, "--coverage-branch", "--version"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
    )
    assert ("--coverage-branch" in with_coverage) == (branch_option.returncode == 0)
    assert "--coverage-toggle" not in with_coverage
    toggle = verilator_command("FROST_COVERAGE=1", "FROST_COVERAGE_TOGGLE=1")
    assert "--coverage-toggle" in toggle and "--public-flat-rw" in toggle
    control = verilator_command("FROST_COVERAGE=1", "FROST_COVERAGE_TOGGLE=control")
    assert "--public-flat-rw" in control
    assert "--coverage-line --coverage-user +define+FROST_COVERAGE" in control
    assert "--coverage-toggle --coverage-max-width 8" in control
    assert control.index("coverage_control.vlt") < control.index(" -f ")
    assert "--coverage" not in verilator_command("FROST_COVERAGE_TOGGLE=control")
    invalid = subprocess.run(
        [*make, "FROST_COVERAGE=1", "FROST_COVERAGE_TOGGLE=typo", "-n"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert invalid.returncode != 0
    assert "FROST_COVERAGE_TOGGLE must be 0, 1, or control" in invalid.stderr

    # The prebuilt stand-in records what the simulator and its benches receive.
    (build / "Vtop.mk").touch()
    simulator = build / "Vtop"
    simulator.write_text(
        f"#!{sys.executable}\n"
        "from pathlib import Path\n"
        "import os, sys\n"
        "Path('arguments').write_text('\\n'.join(sys.argv[1:]))\n"
        "Path('visibility').write_text(os.environ['FROST_SELECTIVE_VISIBILITY'])\n"
        "Path(os.environ['COCOTB_RESULTS_FILE']).write_text(\n"
        "    '<testsuites><testsuite><testcase name=\"stand_in\" '"
        "'classname=\"make_test\"/></testsuite></testsuites>')\n"
    )
    simulator.chmod(0o755)
    coverage_file = tmp_path / "runs" / f"{top}.dat"
    result = subprocess.run(
        [
            *make,
            f"COCOTB_RESULTS_FILE={tmp_path / 'results.xml'}",
            "FROST_COVERAGE=1",
            f"FROST_COVERAGE_FILE={coverage_file}",
            "sim",
        ],
        cwd=tmp_path,
        # The Makefile's own choice replaces a stale value in the environment.
        env={**os.environ, "FROST_SELECTIVE_VISIBILITY": str(int(not selective))},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    arguments = (tmp_path / "arguments").read_text().splitlines()
    assert f"+verilator+coverage+file+{coverage_file}" in arguments
    assert (tmp_path / "visibility").read_text() == str(int(selective))


def test_runtime_only_wraps_opted_in_local_submake(tmp_path: Path) -> None:
    """A downloaded binary and the default build keep their submake recipes."""
    root = Path(__file__).resolve().parents[1]
    build = tmp_path / "sim_build"
    build.mkdir()
    (build / "Vtop.mk").write_text("all:\n\t@true\n")
    command = [*_make_command(root, build), str(build / "Vtop")]
    switch = "FROST_VERILATOR_PREBUILT_RT"
    assert "verilator_runtime.py" not in _dry_run([*command, f"{switch}=0"], tmp_path)
    opted_in = [*command, f"{switch}=1"]
    output = _dry_run(opted_in, tmp_path)
    assert "verilator_runtime.py make -C" in output
    assert f"{switch}=1 -f Vtop.mk" in output
    assert "verilator_runtime.py" not in _dry_run(
        [*opted_in, "FROST_SIM_IMPORT=/model"], tmp_path
    )
