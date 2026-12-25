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

"""Check the isolated APLIC MSI runner without building hardware models."""

import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

import aplic_msi_mutations as runner
from ci_matrix import workflow_jobs


@pytest.mark.parametrize("driver", ["cocotb", "formal"])
def test_staged_runner_inputs(tmp_path: Path, driver: str) -> None:
    """Exercise both runners' imports and runtime fixtures away from the checkout."""
    runner._copy_case(tmp_path, (runner.ROOT / runner.RTL).read_text())
    if driver == "cocotb":
        script = """
import test_run_cocotb as sim
import random_start_sweep
import irq_latency_limits
from cocotb_tests.aplic import test_aplic_msi
assert sim.TEST_REGISTRY["aplic_msi"].python_test_module == test_aplic_msi.__name__
irq_latency_limits.reference_profile()
"""
    else:
        script = """
from pathlib import Path
import test_run_formal as formal
proof = Path("formal/aplic.sby").resolve()
for task in ("msi_prove", "msi_bmc"):
    cfg = formal.sby_config.source(proof).task(task)
    formal.check_formal_input_contract("aplic", task, proof.parent, cfg)
formal.write_yosys_header_wrapper(Path("wrapper.py"))
"""
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sys\nsys.path[:0] = ['tests', 'verif']\n" + script,
        ],
        cwd=tmp_path,
        check=True,
        timeout=30,
    )


def test_msi_job_selects_each_fault() -> None:
    """Each CI row must select precisely its named fault in the pinned image."""
    job = workflow_jobs()["test-aplic-msi-mutations"]
    assert job["strategy"]["matrix"] == {"fault": list(runner.MUTATIONS)}
    assert job["strategy"]["fail-fast"] is False
    assert job["strategy"]["max-parallel"] == 2
    (step,) = (s for s in job["steps"] if "aplic_msi_mutations.py" in s.get("run", ""))
    assert step["env"]["FAULT"] == "${{ matrix.fault }}"
    assert "./scripts/frost.py --image frost-dev:latest run" in step["run"]
    assert 'python3 tests/aplic_msi_mutations.py --fault "$FAULT"' in step["run"]


def test_bench_runs_without_caller_settings_except_the_compiler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A GCC rollback reaches the mutated bench. Other test settings do not."""
    (tmp_path / "tests").mkdir()
    monkeypatch.setenv("FROST_SIM_CXX", "g++")
    monkeypatch.setenv("FROST_HANG_PROBE", "1")
    monkeypatch.setenv("COCOTB_TEST_FILTER", "other")
    assert runner._run("env", tmp_path, "env.log") == 0
    seen = (tmp_path / "env.log").read_text().splitlines()
    assert "FROST_SIM_CXX=g++" in seen
    assert not [line for line in seen if line.startswith(("FROST_HANG", "COCOTB_"))]


def test_bench_requires_directed_assertion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject unrelated assertions, mixed failures and a stale report after setup fails."""
    tests = tmp_path / "tests"
    tests.mkdir()
    report = tests / "results.xml"
    suite = ET.Element("testsuite")
    cases = {
        m.test: ET.SubElement(
            suite,
            "testcase",
            name=m.test,
            classname="cocotb_tests.aplic.test_aplic_msi",
        )
        for m in runner.MUTATIONS.values()
    }
    mutation = runner.MUTATIONS["generator_ie"]
    failure = ET.SubElement(
        cases[mutation.test],
        "failure",
        type="AssertionError",
        message="valid at cycle 8",
    )
    setup_failed = False

    def simulate(command: str, case: Path, log: str) -> int:
        if setup_failed:
            (case / log).write_text(
                "ModuleNotFoundError: No module named 'irq_latency_limits'"
            )
        else:
            ET.ElementTree(suite).write(report)
            (case / log).write_text("Simulation FAILED!")
        return 1

    monkeypatch.setattr(runner, "_run", simulate)
    assert runner._check_bench(tmp_path, mutation) == cases.keys()
    with pytest.raises(RuntimeError, match="test_msi_fairness"):
        runner._check_bench(tmp_path, runner.MUTATIONS["fixed_priority"])
    failure.set("message", "unexpected assertion")
    with pytest.raises(RuntimeError, match=mutation.test):
        runner._check_bench(tmp_path, mutation)
    failure.set("message", "valid at cycle 8")
    ET.SubElement(cases["test_msi_fairness"], "failure", type="TimeoutError")
    with pytest.raises(RuntimeError, match=mutation.test):
        runner._check_bench(tmp_path, mutation)
    setup_failed = True
    with pytest.raises(RuntimeError, match="No fresh"):
        runner._check_bench(tmp_path, mutation)


def test_bmc_requires_the_expected_counterexample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject wrong properties, absent traces, timeouts and solver errors."""
    source = tmp_path / runner.RTL
    source.parent.mkdir(parents=True)
    source.write_text(f"{runner.TRANSITION}\n{runner.CONSERVATION}\n")
    counterexample = """Assert failed in aplic: aplic.sv:1.39-1.71
summary: counterexample trace: engine_0/trace.vcd
DONE (FAIL, rc=2)
aplic:msi_bmc FAILED
  sby exited with code 2
"""
    output = counterexample

    def formal(command: str, case: Path, log: str) -> int:
        (case / log).write_text(output)
        return 1

    monkeypatch.setattr(runner, "_run", formal)
    runner._check_formal(tmp_path, runner.TRANSITION)
    with pytest.raises(RuntimeError, match="aplic.sv:2"):
        runner._check_formal(tmp_path, runner.CONSERVATION)
    for output in (
        counterexample.replace("counterexample trace:", "no trace"),
        counterexample.replace("DONE (FAIL, rc=2)", "DONE (ERROR, rc=16)"),
        counterexample + "aplic:msi_bmc TIMEOUT",
        counterexample + "solver error",
    ):
        with pytest.raises(RuntimeError):
            runner._check_formal(tmp_path, runner.TRANSITION)
