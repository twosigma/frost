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

"""Fast regression tests for standalone simulation-runner result handling."""

import argparse
import contextlib
import importlib.util
import json
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import ModuleType

import pytest
import yaml  # type: ignore[import-untyped]

import test_arch_compliance
import test_run_cocotb
import test_riscv_tests
import test_riscv_torture


def _failed_simulation() -> subprocess.CompletedProcess[str]:
    """Return a representative simulator infrastructure failure."""
    return subprocess.CompletedProcess(
        args=["make"],
        returncode=2,
        stdout="",
        stderr="Verilator build failed",
    )


@pytest.mark.parametrize("directory", ["tests", "tests/net10g"])
@pytest.mark.parametrize("from_command_line", [False, True])
def test_make_passes_test_filter_as_data(
    tmp_path: Path, directory: str, from_command_line: bool
) -> None:
    """The actual results recipe passes regex punctuation to the simulator."""
    if shutil.which("cocotb-config") is None or shutil.which("verilator") is None:
        pytest.skip("requires the cocotb Verilator makefiles")

    root = Path(__file__).resolve().parents[1]
    result = tmp_path / "results.xml"
    observed = tmp_path / "filter.txt"
    simulator = tmp_path / "Vtop"
    simulator.write_text(
        "#!/usr/bin/env python3\n"
        "import os\n"
        "from pathlib import Path\n"
        f"Path({str(observed)!r}).write_text(os.environ['COCOTB_TEST_FILTER'])\n"
        f"Path({str(result)!r}).write_text("  # cocotb still checks the result file
        "'<testsuites><testsuite><testcase name=\"probe\"/></testsuite></testsuites>')\n"
    )
    simulator.chmod(0o755)

    test_filter = r"(test_first|test_second) ['x']\$$"
    env = dict(os.environ)
    env.pop("COCOTB_TEST_FILTER", None)
    command = [
        "make",
        "-o",
        str(simulator),
        "regression",
        f"SIM_BUILD={tmp_path}",
        f"COCOTB_RESULTS_FILE={result}",
    ]
    if from_command_line:
        command.append(f"COCOTB_TEST_FILTER={test_filter}")
    else:
        env["COCOTB_TEST_FILTER"] = test_filter
    completed = subprocess.run(
        command,
        cwd=root / directory,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )

    output = completed.stdout + completed.stderr
    assert "syntax error" not in output, output
    assert completed.returncode == 0, output
    assert observed.read_text() == test_filter


@pytest.mark.parametrize("app", ["vec_smoke", "vec_state_test"])
@pytest.mark.parametrize(
    ("arguments", "external", "expected", "has_matrix"),
    [
        ((), "", 0, False),
        (("-GVECTOR=1",), "", 0, True),
        (("-GVECTOR=1", "-GVECTOR_ADVERTISE=1"), "", 1, True),
        (("-GVECTOR=1", "-GVECTOR_ADVERTISE=1"), "-GVECTOR_ADVERTISE=0", 0, True),
        (("-GVECTOR=1",), "-GVECTOR_ADVERTISE=1", 1, True),
        (
            ("-GVECTOR=1", "-GVECTOR_ADVERTISE=1"),
            "-GVECTOR=0 -GVECTOR_ADVERTISE=0",
            0,
            False,
        ),
    ],
)
def test_misa_expectation_follows_simulation_parameters(
    monkeypatch: pytest.MonkeyPatch,
    app: str,
    arguments: tuple[str, ...],
    external: str,
    expected: int,
    has_matrix: bool,
) -> None:
    """Program builds and debugger checks agree with the final vector parameters."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "sw/apps"))
    import compile_app

    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", external)
    monkeypatch.setenv("EXTRA_CFLAGS", "-DVEC_VLEN=256")
    observed = []

    def compile_fixture(*args: object, **kwargs: object) -> bool:
        observed.append(os.environ["EXTRA_CFLAGS"])
        return True

    monkeypatch.setattr(compile_app, "compile_app", compile_fixture)
    runner = test_run_cocotb.CocotbRunner(
        "cocotb_tests.test_real_program", "frost", app, arguments
    )
    try:
        assert runner.setup_environment()["FROST_EXPECT_MISA_V"] == str(expected)
        assert runner._compile_app()
        flags = f"-DVEC_VLEN=256 -DVEC_ADVERTISE={expected}"
        if has_matrix:
            # Disabling misa.V advertisement leaves the vector hardware enabled.
            flags += (
                " -DFROST_VECTOR_ZVVM_STATE=1 -DFROST_VECTOR_ZVVM_TILE=1"
                " -DFROST_VECTOR_ZVVM_INT=1 -DFROST_VECTOR_ZVVM_BF16=1"
            )
        assert observed == [flags]
        assert os.environ["EXTRA_CFLAGS"] == "-DVEC_VLEN=256"
    finally:
        runner.restore_environment()


@pytest.mark.parametrize("name", ["opensbi_smoke", "opensbi_smoke_vector_v256"])
def test_opensbi_payload_and_dtb_follow_misa_v(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    """The simulation parameters override any board settings inherited by make."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "sw/apps"))
    import compile_app

    apps = tmp_path / "sw/apps"
    smoke = apps / "opensbi_smoke"
    smoke.mkdir(parents=True)
    # The DTB builder reads the tag granule from sw/common/ddr_layout.mk.
    (apps.parent / "common").symlink_to(test_run_cocotb.SW_APPS_DIR.parent / "common")
    for filename in ("Makefile", "sw.mem", "sw_ddr.mem"):
        (smoke / filename).touch()
    monkeypatch.setattr(compile_app, "get_apps_directory", lambda: apps)
    vector = name == "opensbi_smoke_vector_v256"
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", "")
    monkeypatch.delenv("FROST_RVY", raising=False)
    monkeypatch.setenv("FROST_LINUX_BOARD", "vcu118")
    monkeypatch.setenv("FROST_LINUX_VECTOR", "0" if vector else "1")
    monkeypatch.setenv("FROST_LINUX_VLEN", "512")
    builds: list[dict[str, str]] = []

    def run(
        command: list[str], *, env: dict[str, str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if command[1] != "clean":
            builds.append(env)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(compile_app.subprocess, "run", run)
    runner = test_run_cocotb.CocotbRunner.for_test(name)
    try:
        assert runner.setup_environment()["FROST_EXPECT_MISA_V"] == str(int(vector))
        assert runner._compile_app()
        (env,) = builds
        assert env["FROST_LINUX_BOARD"] == "x3"
        assert env["FROST_LINUX_RVY_HYBRID"] == "1"
        assert env.get("FROST_LINUX_VECTOR") == ("1" if vector else None)
        assert env.get("FROST_LINUX_VLEN") == ("256" if vector else None)
    finally:
        runner.restore_environment()


@pytest.mark.parametrize(
    ("arguments", "external", "expected"),
    [
        ((), "", "0"),
        (("-GPERF_COUNTERS=1",), "", "1"),
        (("-GPERF_COUNTERS=1",), "-GPERF_COUNTERS=0", "0"),
        (("-GVECTOR=1", "-GVECTOR_ADVERTISE=1"), "-GPERF_COUNTERS=1", "1"),
    ],
)
def test_debug_misa_x_follows_profiling(
    monkeypatch: pytest.MonkeyPatch,
    arguments: tuple[str, ...],
    external: str,
    expected: str,
) -> None:
    """Debug reads include X exactly when the build has profiling counters."""
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", external)
    runner = _soc_runner(arguments)
    try:
        assert runner.setup_environment()["FROST_EXPECT_MISA_X"] == expected
    finally:
        runner.restore_environment()


@pytest.mark.parametrize(
    ("arguments", "external"),
    [
        (("-GVECTOR_ADVERTISE=1",), ""),
        (("-GVECTOR=1", "-GVECTOR_ADVERTISE=1"), "-GVECTOR=0"),
        ((), "-GVECTOR=0 -GVECTOR_ADVERTISE=1"),
    ],
)
def test_vector_advertisement_requires_the_unit(
    monkeypatch: pytest.MonkeyPatch,
    arguments: tuple[str, ...],
    external: str,
) -> None:
    """Reject a vector ISA claim when the final parameters remove the unit."""
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", external)
    runner = test_run_cocotb.CocotbRunner(
        "cocotb_tests.test_real_program", "frost", "vec_state_test", arguments
    )
    try:
        with pytest.raises(ValueError, match="VECTOR_ADVERTISE=1 requires VECTOR=1"):
            runner.setup_environment()
    finally:
        runner.restore_environment()


@pytest.mark.parametrize("vlen", (128, 256, 512))
def test_registered_vector_smoke_expects_advertisement(
    monkeypatch: pytest.MonkeyPatch, vlen: int
) -> None:
    """The standalone smoke entry checks the advertised vector configuration."""
    monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
    runner = test_run_cocotb.CocotbRunner.from_config(
        test_run_cocotb.TEST_REGISTRY[f"vec_smoke_v{vlen}"]
    )
    try:
        assert runner._expected_misa_v() == 1
    finally:
        runner.restore_environment()


def test_riscv_nonzero_simulator_exit_is_a_failure(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A broken simulator invocation must turn the standalone CI job red."""
    status, message = test_riscv_tests.check_pass_fail(_failed_simulation())

    assert status == "FAIL"
    assert "exit code 2" in message
    assert "Verilator build failed" in capsys.readouterr().out


@pytest.mark.parametrize("torture", [False, True])
@pytest.mark.parametrize(
    "evidence",
    [
        "good",
        "banner only",
        "no pass",
        "pass then fail",
        "fail then pass",
        "duplicate verdict",
        "quoted verdict",
        "wrong app",
        "two boots",
        "stale xml",
        "wrong case",
        "skipped",
        "failed",
        "invalid xml",
        "invalid record",
    ],
)
def test_suite_requires_guest_verdict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, torture: bool, evidence: str
) -> None:
    """Only this invocation's completed boot and passing XML can earn a pass."""
    app = "riscv_torture" if torture else "riscv_tests"
    source = tmp_path / "test.S"
    signature = "00000001\n" * test_riscv_torture._TOTAL_WORDS if torture else ""
    source.with_suffix(".reference_output").write_text(signature)
    xml = tmp_path / "custom.xml"
    case = '<testcase name="test_real_program"/>'
    xml.write_text(f"<testsuite>{case}</testsuite>")
    monkeypatch.setattr(test_riscv_tests, "TESTS_DIR", tmp_path)
    monkeypatch.setattr(
        test_riscv_tests, "RISCV_TESTS_APP_DIR", tmp_path / "riscv_tests"
    )
    monkeypatch.setattr(test_riscv_tests, "compile_isa_test", lambda *_: True)
    monkeypatch.setattr(
        test_riscv_torture, "TORTURE_APP_DIR", tmp_path / "riscv_torture"
    )
    monkeypatch.setattr(test_riscv_torture, "TORTURE_REFERENCES_DIR", tmp_path)
    monkeypatch.setattr(test_riscv_torture, "compile_test", lambda *_: True)
    runner = test_run_cocotb.CocotbRunner
    monkeypatch.setattr(
        runner, "setup_environment", lambda _: {"COCOTB_RESULTS_FILE": str(xml)}
    )
    monkeypatch.setattr(runner, "_verilator_needs_rebuild", lambda *_: False)
    monkeypatch.setattr(runner, "_update_verilator_toplevel_marker", lambda *_: None)

    def simulate(
        *_: object, env: dict[str, str], **__: object
    ) -> subprocess.CompletedProcess[str]:
        pass_line = "<<PASS>>" if torture else "#00000002 <<PASS>>"
        verdict = {
            "no pass": "",
            "pass then fail": f"{pass_line}\n<<FAIL>> test 7",
            "fail then pass": f"<<FAIL>>\n{pass_line}",
            "duplicate verdict": f"{pass_line}\n{pass_line}",
            "quoted verdict": f"Expected behavior: success_marker={pass_line}",
        }.get(evidence, pass_line)
        uart = signature + verdict
        log = "Expected behavior: success_marker=<<PASS>>\n"
        if not torture:
            log += "#ffffffff <<PASS>>\n"
        if evidence != "banner only":
            log += (
                uart.replace("00000001", "0000INFO cocotb: progress\n0001")
                if evidence == "good"
                else uart
            )
            record = {
                "app": "other" if evidence == "wrong app" else app,
                "runs": [uart] * (2 if evidence == "two boots" else 1),
            }
            if output := env.get("FROST_GUEST_RESULT_FILE"):
                Path(output).write_text(
                    "{" if evidence == "invalid record" else json.dumps(record)
                )
        if evidence != "stale xml":
            report = {
                "wrong case": '<testcase name="other"/>',
                "skipped": '<testcase name="test_real_program"><skipped/></testcase>',
                "failed": '<testcase name="test_real_program"><failure/></testcase>',
                "invalid xml": "<testcase>",
            }.get(evidence, case)
            xml.write_text(f"<testsuite>{report}</testsuite>")
        return subprocess.CompletedProcess(["make"], 0, log, "")

    monkeypatch.setattr(test_riscv_tests, "run_in_process_group", simulate)
    result = (
        test_riscv_torture.run_single_test(source, "verilator")
        if torture
        else test_riscv_tests.run_single_isa_test(source, "rv64ui", "verilator")
    )
    assert result.status == ("PASS" if evidence == "good" else "FAIL"), result
    if evidence == "good" and not torture:
        assert isinstance(result, test_riscv_tests.TestResult)
        assert result.body == "TESTNUM=2"


def test_arch_timeout_is_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Architecture-test timeouts must not disappear into the skip count."""
    source = tmp_path / "add-01.S"
    reference = tmp_path / "add-01.reference_output"
    source.write_text("")
    reference.write_text("00000000\n")
    monkeypatch.setattr(
        test_arch_compliance, "get_reference_path", lambda *_: reference
    )
    monkeypatch.setattr(
        test_arch_compliance, "compile_test", lambda *_, **__: (True, "")
    )
    monkeypatch.setattr(test_arch_compliance, "run_simulation", lambda **_: None)

    result = test_arch_compliance.run_single_test(source, "I")

    assert result.status == "FAIL"
    assert "timed out" in result.message


@pytest.mark.parametrize(
    ("signature", "status", "detail"),
    (
        ("00000001\n", "PASS", ""),
        ("00000002\n", "FAIL", "mismatch in run 1"),
        ("00000001 00000000\n", "FAIL", "actual=2 words"),
        ("00000001\n00000002\n", "FAIL", "run 2"),
        ("00000001\n\n", "FAIL", "run 2"),
        ("", "FAIL", "no signature"),
        (None, "FAIL", "no signature"),
    ),
)
def test_arch_checks_the_signature_the_bench_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    signature: str | None,
    status: str,
    detail: str,
) -> None:
    """Every run's signature must match the reference, and a missing one fails."""
    source = tmp_path / "add-01.S"
    reference = tmp_path / "add-01.reference_output"
    signature_file = tmp_path / "arch_signature.txt"
    source.write_text("")
    reference.write_text("00000001\n")
    monkeypatch.setattr(
        test_arch_compliance, "get_reference_path", lambda *_: reference
    )
    monkeypatch.setattr(test_arch_compliance, "SIGNATURE_FILE", signature_file)
    monkeypatch.setattr(
        test_arch_compliance, "initial_signature", lambda _: ["deadbeef"]
    )
    monkeypatch.setattr(
        test_arch_compliance, "compile_test", lambda *_, **__: (True, "")
    )

    def run_simulation(**_: object) -> subprocess.CompletedProcess[str]:
        if signature is not None:
            signature_file.write_text(signature)
        return subprocess.CompletedProcess(["make"], 0, "<<PASS>>\n", "")

    monkeypatch.setattr(test_arch_compliance, "run_simulation", run_simulation)

    result = test_arch_compliance.run_single_test(source, "I")

    assert result.status == status
    assert detail in result.message


def test_arch_signature_location_comes_from_the_elf_symbols(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The bench reads end - begin bytes at frost_bram_signature."""
    symbols = (
        "000000000003ec90 A frost_bram_signature\n"
        "                 U undefined_symbol\n"
        "0000000080006000 D begin_signature\n"
        "0000000080007370 D end_signature\n"
    )
    commands: list[list[str]] = []

    def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, symbols, "")

    monkeypatch.setenv("RISCV_PREFIX", "riscv64-unknown-elf-")
    monkeypatch.setattr(test_arch_compliance.subprocess, "run", run)

    location = test_arch_compliance.signature_location(tmp_path / "sw.elf")

    assert location == (0x3EC90, 0x1370)
    assert commands == [["riscv64-unknown-elf-nm", str(tmp_path / "sw.elf")]]


def test_arch_missing_reference_fails_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A selected arch test without a committed reference fails an extension run."""
    source = tmp_path / "fadd_b1-01.S"
    source.write_text("")
    monkeypatch.setattr(
        test_arch_compliance, "discover_tests", lambda *_, **__: [source]
    )
    monkeypatch.setattr(
        test_arch_compliance,
        "get_reference_path",
        lambda *_: tmp_path / "fadd_b1-01.reference_output",
    )

    def compile_test(*_: object, **__: object) -> tuple[bool, str]:
        raise AssertionError("the runner built a test that has no reference")

    monkeypatch.setattr(test_arch_compliance, "compile_test", compile_test)
    monkeypatch.setattr(sys, "argv", ["test_arch_compliance.py", "--extensions", "F"])

    assert test_arch_compliance.main() == 1


def _torture_generator() -> ModuleType:
    path = test_riscv_torture.TORTURE_APP_DIR / "generate_tests.py"
    spec = importlib.util.spec_from_file_location("generate_tests", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(
    not shutil.which("spike") or not shutil.which("riscv64-linux-gcc"),
    reason="needs Spike and the RISC-V compiler",
)
def test_torture_footer(tmp_path: Path) -> None:
    """Exercise the shared footer independently of the generated references."""
    source = tmp_path / "sentinel.S"
    source.write_text(
        """
        .section .text.init
        .globl _start
    _start:
        li t0, 0x6000
        csrs mstatus, t0
        csrwi fflags, 1
        li x5, 0x123456789abcdef0
        j _torture_test_end
        .data
        .align 3
    _torture_data:
        .word 0x01020304
        .space 1016
        .word 0xfedcba98
    #include "frost_footer.S"
    """
    )
    _, status, message = _torture_generator().generate_one_reference(
        source, output_dir=tmp_path
    )
    assert status == "OK", message
    signature = test_riscv_torture.load_reference(
        tmp_path / "sentinel.reference_output"
    )
    assert signature[10:12] == ["9abcdef0", "12345678"]
    assert signature[128:132] == ["00000001", "00000000", "00000008", "01020304"]
    assert signature[386] == "fedcba98"
    assert test_riscv_torture.compare_signatures(signature, signature)[0]
    for i in (10, 11, 128, 129, 130, 131, 386):
        wrong = signature.copy()
        wrong[i] = "aaaaaaaa"
        assert not test_riscv_torture.compare_signatures(wrong, signature)[0]


def test_torture_incomplete_roster(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A missing source or reference must fail the batch before simulation."""
    monkeypatch.setattr(test_riscv_torture, "TORTURE_TESTS_DIR", tmp_path)
    monkeypatch.setattr(test_riscv_torture, "TORTURE_REFERENCES_DIR", tmp_path)
    (tmp_path / "paired.S").touch()
    (tmp_path / "paired.reference_output").touch()
    missing = tmp_path / "missing.S"
    missing.touch()
    (tmp_path / "orphan.reference_output").touch()
    assert test_riscv_torture.run_single_test(missing, "verilator").status == "FAIL"
    results = test_riscv_torture.run_all_tests("verilator")
    assert [(r.test_name, r.status) for r in results] == [
        ("missing", "FAIL"),
        ("orphan", "FAIL"),
    ]


@pytest.mark.parametrize("timeout", [False, True])
def test_torture_generation_failure_preserves_pair(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, timeout: bool
) -> None:
    """A compiler failure or a Spike timeout must leave the old pair intact."""
    generator = _torture_generator()
    for name in ("SCRIPT_DIR", "TESTS_DIR", "REFERENCES_DIR"):
        monkeypatch.setattr(generator, name, tmp_path)
    src = tmp_path / "test_001.S"
    ref = tmp_path / "test_001.reference_output"
    src.write_text("old source")
    ref.write_text("old reference")

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "spike":
            raise subprocess.TimeoutExpired(cmd, 120)
        return subprocess.CompletedProcess(cmd, 0 if timeout else 1, "", "bad input")

    monkeypatch.setattr(shutil, "which", lambda tool: tool)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(
        sys, "argv", ["generate_tests.py", "--generate", "--count", "1"]
    )
    assert generator.main() == 1
    assert src.read_text() == "old source"
    assert ref.read_text() == "old reference"


def test_torture_timeout_is_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Torture-test timeouts must not make the direct CI runner succeed."""
    source = tmp_path / "test_0000.S"
    reference = tmp_path / "test_0000.reference_output"
    source.write_text("")
    reference.write_text("00000000\n")
    monkeypatch.setattr(test_riscv_torture, "get_reference_path", lambda *_: reference)
    monkeypatch.setattr(test_riscv_torture, "compile_test", lambda *_: True)
    monkeypatch.setattr(test_riscv_torture, "run_simulation", lambda *_, **__: None)

    result = test_riscv_torture.run_single_test(source, "verilator")

    assert result.status == "FAIL"
    assert "timed out" in result.message


def test_torture_signature_does_not_hide_a_simulator_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed bench must fail torture even after a matching signature dump."""
    source = tmp_path / "test_0000.S"
    reference = tmp_path / "test_0000.reference_output"
    reference.write_text("00000001\n")
    monkeypatch.setattr(test_riscv_torture, "get_reference_path", lambda *_: reference)
    monkeypatch.setattr(test_riscv_torture, "compile_test", lambda *_: True)
    monkeypatch.setattr(
        test_riscv_torture,
        "run_simulation",
        lambda *_, **__: subprocess.CompletedProcess(
            ["make"], 2, "00000001\n<<PASS>>\n", "NIC access guard failed"
        ),
    )

    result = test_riscv_torture.run_single_test(source, "verilator")

    assert result.status == "FAIL"
    assert "exit code 2" in result.message


def test_arch_shards_partition_tests_by_case_count(tmp_path: Path) -> None:
    """Arch-test shards are disjoint, cover every test, and balance case counts."""
    tests = []
    for index, cases in enumerate((900, 500, 400, 300, 200, 100, 50)):
        source = tmp_path / f"t{index}-01.S"
        source.write_text("".join(f"inst_{n}:\n" for n in range(cases)))
        tests.append(source)

    shards = [test_arch_compliance.select_shard(tests, k, 3) for k in (1, 2, 3)]

    assert sorted(t for shard in shards for t in shard) == sorted(tests)
    loads = [
        sum(test_arch_compliance._count_test_cases(t) for t in shard)
        for shard in shards
    ]
    assert loads == [900, 800, 750]


def _generate_references() -> ModuleType:
    """Load sw/apps/arch_test/generate_references.py as a module."""
    path = test_arch_compliance.ARCH_TEST_APP_DIR / "generate_references.py"
    spec = importlib.util.spec_from_file_location("generate_references", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_arch_reference_paths_keep_the_suite() -> None:
    """Runner and generator map a test in a src subdirectory under its suite too."""
    generator = _generate_references()
    src = test_arch_compliance.SUITE_ROOT / "rv32i_m" / "F" / "src"
    refs = test_arch_compliance.REFERENCES_DIR / "rv32i_m" / "F"
    for test, reference in (
        (src / "fadd_b1-01.S", refs / "fadd_b1-01.reference_output"),
        (
            src / "fmadd_b15" / "fmadd_b15-001.S",
            refs / "fmadd_b15" / "fmadd_b15-001.reference_output",
        ),
    ):
        assert test_arch_compliance.get_reference_path(test) == reference
        assert generator.reference_path(test) == reference


def test_arch_empty_shard_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty --shard is a usage error, not an unsharded run."""

    def run_extension_tests(*_: object, **__: object) -> list[object]:
        raise AssertionError("the runner started tests")

    monkeypatch.setattr(
        test_arch_compliance, "run_extension_tests", run_extension_tests
    )
    monkeypatch.setattr(
        sys, "argv", ["test_arch_compliance.py", "--extensions", "F", "--shard", ""]
    )
    with pytest.raises(SystemExit) as exit_info:
        test_arch_compliance.main()
    assert exit_info.value.code == 2


def test_signature_alignment_accepts_a_commented_define(tmp_path: Path) -> None:
    """A trailing comment on FROST_SIG_ALIGN does not hide its value."""
    generator = _generate_references()
    header = (generator.SCRIPT_DIR / "model_test.h").read_text()
    commented = header.replace(
        "#define FROST_SIG_ALIGN 4", "#define FROST_SIG_ALIGN 4 // 16 B"
    )
    assert commented != header
    (tmp_path / "model_test.h").write_text(commented)
    assert generator._signature_alignment(tmp_path / "model_test.h") == (4, 4)


def test_torture_rejects_matching_log_with_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Even a complete matching signature in the simulator log cannot pass a case."""
    source = tmp_path / "test.S"
    reference = "00000001\n" * test_riscv_torture._TOTAL_WORDS
    source.with_suffix(".reference_output").write_text(reference)
    monkeypatch.setattr(test_riscv_torture, "TORTURE_REFERENCES_DIR", tmp_path)
    monkeypatch.setattr(test_riscv_torture, "compile_test", lambda *_: True)
    log = subprocess.CompletedProcess(["make"], 0, reference + "<<PASS>>\n", "<<FAIL>>")
    monkeypatch.setattr(test_riscv_torture, "run_simulation", lambda *a, **kw: log)
    assert test_riscv_torture.run_single_test(source, "verilator").status == "FAIL"


@pytest.mark.parametrize(
    "words",
    [
        0,
        test_riscv_torture._TOTAL_WORDS - 1,
        test_riscv_torture._TOTAL_WORDS + 1,
        2 * test_riscv_torture._TOTAL_WORDS,
        "malformed",
        "mismatch",
    ],
)
def test_torture_requires_one_complete_matching_signature(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, words: int | str
) -> None:
    """An actual pass marker cannot rescue a bad dump, even with a good log."""
    source = tmp_path / "test.S"
    reference = "00000001\n" * test_riscv_torture._TOTAL_WORDS
    source.with_suffix(".reference_output").write_text(reference)
    monkeypatch.setattr(test_riscv_torture, "TORTURE_REFERENCES_DIR", tmp_path)
    monkeypatch.setattr(test_riscv_torture, "compile_test", lambda *_: True)
    if isinstance(words, int):
        actual = "00000001\n" * words
    elif words == "malformed":
        # Even layout-dependent registers must be well-formed.
        actual = reference[:36] + "xxxxxxxx\n" + reference[45:]
    else:
        actual = "00000002\n" + reference[9:]
    result = test_riscv_tests.GuestRun(
        0, reference + "<<PASS>>", "", actual + "<<PASS>>"
    )
    monkeypatch.setattr(test_riscv_torture, "run_simulation", lambda *a, **kw: result)
    assert test_riscv_torture.run_single_test(source, "verilator").status == "FAIL"


@pytest.mark.parametrize(
    "runner",
    (
        lambda: test_arch_compliance.run_extension_tests("I", parallel=2),
        lambda: test_riscv_tests.run_suite_tests("rv64ui", "verilator", parallel=2),
        lambda: test_riscv_torture.run_all_tests("verilator", parallel=2),
    ),
)
def test_unsafe_parallel_runner_modes_fail_before_starting(
    runner: Callable[[], object],
) -> None:
    """Parallel runs must fail before starting: workers would share build and result files."""
    with pytest.raises(ValueError, match="workers share application outputs"):
        runner()


@pytest.mark.parametrize("imem_images", (False, True))
def test_cocotb_runner_removes_every_program_memory_symlink(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, imem_images: bool
) -> None:
    """A completed app run removes every program-memory symlink it made in tests/.

    With GENERATE_IMEM_INIT=1, the run links the instruction memory's
    block-RAM images as well.
    """
    test_directory = tmp_path / "tests"
    app_directory = tmp_path / "sw" / "apps" / "sample"
    test_directory.mkdir()
    app_directory.mkdir(parents=True)
    monkeypatch.delenv("GENERATE_IMEM_INIT", raising=False)
    mem_names: tuple[str, ...] = test_run_cocotb.PROGRAM_MEMORY_FILENAMES
    if imem_images:
        mem_names += test_run_cocotb.IMEM_BANK_IMAGE_FILENAMES
    for mem_name in mem_names:
        (app_directory / mem_name).write_text("00\n")

    runner = test_run_cocotb.CocotbRunner(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="sample",
        extra_env=(("GENERATE_IMEM_INIT", "1"),) if imem_images else (),
    )
    runner.test_directory = test_directory
    runner.repository_root_directory = tmp_path
    monkeypatch.setattr(runner, "_compile_app", lambda: True)
    monkeypatch.setattr(
        runner,
        "_get_program_memory_file",
        lambda: "../sw/apps/sample/sw.mem",
    )
    monkeypatch.setattr(runner, "setup_environment", lambda: {})
    monkeypatch.setattr(runner, "_verilator_needs_rebuild", lambda _path: False)
    monkeypatch.setattr(runner, "_update_verilator_toplevel_marker", lambda _path: None)

    def simulation_run(
        *_args: object, **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        linked = {path.name for path in test_directory.iterdir() if path.is_symlink()}
        assert linked == set(mem_names)
        (test_directory / "results.xml").write_text(
            '<testsuites><testsuite><testcase name="sample"/></testsuite></testsuites>'
        )
        return subprocess.CompletedProcess(args=["make"], returncode=0)

    monkeypatch.setattr(subprocess, "run", simulation_run)

    runner.run_simulation()

    for mem_name in mem_names:
        assert not (test_directory / mem_name).exists()
        assert not (test_directory / mem_name).is_symlink()


def test_seed_sweep_links_program_images_from_repository_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Shared memory targets are relative to the link in tests/."""
    tests = tmp_path / "tests"
    tests.mkdir()
    image = tmp_path / "sw" / "apps" / "hello_world" / "sw.mem"
    image.parent.mkdir(parents=True)
    image.write_text("00\n")
    link = tests / "sw.mem"
    target = "../sw/apps/hello_world/sw.mem"

    monkeypatch.chdir(tmp_path)
    test_run_cocotb.CocotbRunner._ensure_symlink(link, target)
    assert os.readlink(link) == target
    assert link.resolve() == image

    image.unlink()
    with pytest.raises(FileNotFoundError, match="program memory image"):
        test_run_cocotb.CocotbRunner._ensure_symlink(link, target)


@pytest.mark.parametrize(
    ("fresh_report", "test_filter"),
    (
        (None, None),
        ("invalid XML", None),
        ("<testsuites/>", None),
        ("<testsuite><testcase><failure/></testcase></testsuite>", None),
        ("<testsuite><testcase><error/></testcase></testsuite>", None),
        ('<testsuite><testcase name="sample"><skipped/></testcase></testsuite>', None),
        (
            '<testsuite><testcase name="sample"><skipped/></testcase>'
            '<testcase name="other"/></testsuite>',
            "sample$",
        ),
    ),
)
def test_cocotb_runner_rejects_zero_exit_without_fresh_passing_tests(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fresh_report: str | None,
    test_filter: str | None,
) -> None:
    """A stale pass and zero make exit cannot stand in for a simulator run."""
    report_path = tmp_path / "custom-results.xml"
    report_path.write_text(
        '<testsuites><testsuite><testcase name="stale"/></testsuite></testsuites>'
    )
    if test_filter:
        # A skipped matching case cannot satisfy the requested selection.
        monkeypatch.setenv("COCOTB_TEST_FILTER", test_filter)
    runner = test_run_cocotb.CocotbRunner(
        python_test_module="cocotb_tests.test_sample",
        hdl_toplevel_module="cdb_arbiter",
        extra_env=(("COCOTB_TEST_FILTER", test_filter),) if test_filter else (),
    )
    runner.test_directory = tmp_path
    env = {"COCOTB_RESULTS_FILE": str(report_path)}
    if test_filter:
        env["COCOTB_TEST_FILTER"] = os.environ["COCOTB_TEST_FILTER"]
    monkeypatch.setattr(runner, "setup_environment", lambda: env)
    monkeypatch.setattr(runner, "_verilator_needs_rebuild", lambda _path: False)

    def simulation_run(
        *_args: object, **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        assert not report_path.exists()
        if fresh_report is not None:
            report_path.write_text(fresh_report)
        return subprocess.CompletedProcess(args=["make"], returncode=0)

    monkeypatch.setattr(subprocess, "run", simulation_run)
    with pytest.raises(RuntimeError, match="report"):
        runner.run_simulation()


def test_cocotb_report_counts_only_executed_cases(tmp_path: Path) -> None:
    """A skip cannot satisfy a filter or increase the number of passes."""
    path = tmp_path / "results.xml"
    path.write_text(
        '<testsuite><testcase name="async"><skipped/></testcase>'
        '<testcase classname="bench" name="sync"/></testsuite>'
    )
    assert test_run_cocotb.check_cocotb_report(path) == 1
    assert test_run_cocotb.check_cocotb_report(path, r"^bench\.sync$") == 1
    with pytest.raises(RuntimeError, match="matching"):
        test_run_cocotb.check_cocotb_report(path, "async$")


@pytest.mark.parametrize(
    ("stdout", "stderr", "returncode", "failed"),
    (
        ("verilator -GMEM_RESPONSE_ERRORS=1\nTESTS=1 PASS=1 FAIL=0", "", 0, False),
        ("verilator -GENABLE_RESPONSE_ERRORS=1", "", 0, False),
        ("", "   15.00ns ERROR    cocotb.frost  failed to start", 0, True),
        (
            "",
            "   15.00ns \x1b[31mERROR\x1b[0m    cocotb.frost  failed to start",
            0,
            True,
        ),
        ("", "%Error: failure to elaborate", 0, True),
        ("", "AssertionError: unexpected value", 0, True),
        ("** TESTS=2 PASS=1 FAIL=1 SKIP=0 **", "", 0, True),
        ("passed=1 failed=1", "", 0, True),
        (None, None, 2, True),
    ),
)
def test_cocotb_failure_scan_recognizes_diagnostics(
    stdout: str | None, stderr: str | None, returncode: int, failed: bool
) -> None:
    """A captured compiler command is distinct from a failure diagnostic."""
    runner = test_run_cocotb.CocotbRunner.for_test("cdb_arbiter")
    result = subprocess.CompletedProcess(["make"], returncode, stdout, stderr)

    assert runner.check_for_failures(result) == failed


@pytest.mark.parametrize(
    "missing_marker",
    (None, ".last_toplevel", ".last_cocotb_libs", ".last_verilator_extra_args"),
)
def test_cocotb_partial_verilation_without_binary_requires_clean(
    tmp_path: Path, missing_marker: str | None
) -> None:
    """A failed compile's Vtop.mk must not build the next test's wrong model."""
    runner = test_run_cocotb.CocotbRunner(
        python_test_module="cocotb_tests.if_stage.test_rvc_decompressor",
        hdl_toplevel_module="rvc_decompressor",
    )
    (tmp_path / "Vtop.mk").write_text("# Generated before a fatal IMMU warning\n")
    if missing_marker is not None:
        runner._update_verilator_toplevel_marker(tmp_path)
        (tmp_path / missing_marker).unlink()

    assert not (tmp_path / "Vtop").exists()
    assert runner._verilator_needs_rebuild(tmp_path)


def test_cocotb_fresh_and_matching_builds_keep_incremental_compilation(
    tmp_path: Path,
) -> None:
    """Allow fresh builds and reuse only artifacts with matching metadata."""
    runner = test_run_cocotb.CocotbRunner(
        python_test_module="cocotb_tests.if_stage.test_rvc_decompressor",
        hdl_toplevel_module="rvc_decompressor",
    )
    build = tmp_path / "sim_build"
    assert not runner._verilator_needs_rebuild(build)
    build.mkdir()
    assert not runner._verilator_needs_rebuild(build)

    (build / "Vtop.mk").write_text("# Correct rvc_decompressor build\n")
    runner._update_verilator_toplevel_marker(build)
    assert not runner._verilator_needs_rebuild(build)
    (build / ".last_toplevel").write_text("immu_test_harness")
    assert runner._verilator_needs_rebuild(build)


def _soc_runner(
    verilator_extra_args: tuple[str, ...] = (),
) -> test_run_cocotb.CocotbRunner:
    """Return a whole-SoC runner like the program tests use."""
    return test_run_cocotb.CocotbRunner(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="hello_world",
        verilator_extra_args=verilator_extra_args,
    )


@pytest.mark.parametrize("toplevel", ("frost", "dtm_core"))
def test_random_start_seed_and_build_reuse(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    toplevel: str,
) -> None:
    """Power-up seeds replay on SoC and unit tops without rebuilding per seed."""
    monkeypatch.delenv("FROST_RANDOM_START_SEED", raising=False)
    runner = test_run_cocotb.CocotbRunner(
        python_test_module="unused", hdl_toplevel_module=toplevel
    )
    ordinary_signature = runner._verilator_build_signature()
    assert "FROST_RANDOM_START" not in runner.setup_environment()

    monkeypatch.setenv("FROST_RANDOM_START_SEED", "job-123")
    environment = runner.setup_environment()
    signature = runner._verilator_build_signature()
    assert signature != ordinary_signature
    assert environment["FROST_RANDOM_START"] == "1"
    seed = environment["FROST_RANDOM_START_VERILATOR_SEED"]
    assert 1 <= int(seed) < 2**31
    assert runner.setup_environment()["FROST_RANDOM_START_VERILATOR_SEED"] == seed
    assert "FROST_RANDOM_START_SEED=job-123" in capsys.readouterr().out

    monkeypatch.setenv("FROST_RANDOM_START_SEED", "job-456")
    assert runner.setup_environment()["FROST_RANDOM_START_VERILATOR_SEED"] != seed
    assert runner._verilator_build_signature() == signature
    monkeypatch.delenv("FROST_RANDOM_START_SEED")
    assert runner._verilator_build_signature() == ordinary_signature


def test_ddr_model_seed_draws_repeatable_timing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A seed selects the same timing every time, within range, and prints it."""
    seed = "123456-1-test-verilator-7"
    monkeypatch.setenv("FROST_DDR_MODEL_SEED", seed)
    monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
    monkeypatch.delenv("DDR_MODEL_LATENCY", raising=False)
    runner = _soc_runner()
    timing = test_run_cocotb.ddr_model_timing(seed)
    drawn = tuple(f"-G{name}={value}" for name, value in timing.items())
    assert runner.verilator_extra_args == drawn
    assert _soc_runner().verilator_extra_args == drawn
    assert runner.setup_environment()["FROST_DDR_TIMING_ARGS"].split() == list(drawn)
    signature = runner._verilator_build_signature()
    monkeypatch.setenv("FROST_DDR_MODEL_SEED", "another-job")
    other = _soc_runner()
    assert other._verilator_build_signature() == signature
    assert other.setup_environment()["FROST_DDR_TIMING_ARGS"].split() != list(drawn)
    low, high = test_run_cocotb.DDR_MODEL_LATENCY_RANGE
    assert low <= timing["DDR_MODEL_LATENCY"] <= high
    jitter = timing["DDR_MODEL_LATENCY_JITTER"]
    assert jitter in test_run_cocotb.DDR_MODEL_JITTER_CHOICES
    assert timing["DDR_MODEL_REORDER"] in (0, 1)
    assert f"FROST_DDR_MODEL_SEED={seed}: " in capsys.readouterr().out


def test_ddr_model_seed_also_seeds_cocotb(monkeypatch: pytest.MonkeyPatch) -> None:
    """A job's seed fixes cocotb's random values, unless one is chosen for them."""
    for name in ("FROST_DDR_MODEL_SEED", "COCOTB_RANDOM_SEED", "RANDOM_SEED"):
        monkeypatch.delenv(name, raising=False)
    runner = test_run_cocotb.CocotbRunner(
        python_test_module="unused", hdl_toplevel_module="dtm_core"
    )
    assert "RANDOM_SEED" not in runner.setup_environment()
    monkeypatch.setenv("FROST_DDR_MODEL_SEED", "job-123")
    seed = runner.setup_environment()["RANDOM_SEED"]
    assert 1 <= int(seed) < 2**31
    assert runner.setup_environment()["RANDOM_SEED"] == seed
    monkeypatch.setenv("FROST_DDR_MODEL_SEED", "job-456")
    assert runner.setup_environment()["RANDOM_SEED"] != seed
    monkeypatch.setenv("RANDOM_SEED", "73")
    assert runner.setup_environment()["RANDOM_SEED"] == "73"
    monkeypatch.delenv("RANDOM_SEED")
    # Benches that draw their sequences from COCOTB_RANDOM_SEED keep its value.
    monkeypatch.setenv("COCOTB_RANDOM_SEED", "73")
    assert "RANDOM_SEED" not in runner.setup_environment()


def test_ddr_model_seed_keeps_pinned_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Registry pins, FROST_VERILATOR_EXTRA_ARGS, and DDR_MODEL_LATENCY win."""
    monkeypatch.setenv("FROST_DDR_MODEL_SEED", "7")
    monkeypatch.delenv("DDR_MODEL_LATENCY", raising=False)
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", "-GDDR_MODEL_REORDER=0")
    pinned = ("-GL2_CACHE_BYTES=4096", "-GDDR_MODEL_LATENCY=70")
    arguments = _soc_runner(pinned).verilator_extra_args
    # The draw comes first, so the pins after it win even in Verilator.
    assert arguments[-len(pinned) :] == pinned
    drawn = [argument.split("=")[0] for argument in arguments[: -len(pinned)]]
    assert drawn == ["-GDDR_MODEL_LATENCY_JITTER"]

    monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS")
    monkeypatch.setenv("DDR_MODEL_LATENCY", "80")
    drawn = [argument.split("=")[0] for argument in _soc_runner().verilator_extra_args]
    assert drawn == ["-GDDR_MODEL_LATENCY_JITTER", "-GDDR_MODEL_REORDER"]


def test_ddr_model_timing_needs_a_seed_and_the_soc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a seed, or for a unit bench, the build arguments do not change."""
    monkeypatch.delenv("FROST_DDR_MODEL_SEED", raising=False)
    assert _soc_runner(("-GPERF_COUNTERS=1",)).verilator_extra_args == (
        "-GPERF_COUNTERS=1",
    )
    monkeypatch.setenv("FROST_DDR_MODEL_SEED", "7")
    unit_bench = test_run_cocotb.CocotbRunner(
        python_test_module="cocotb_tests.if_stage.test_rvc_decompressor",
        hdl_toplevel_module="rvc_decompressor",
    )
    assert unit_bench.verilator_extra_args == ()


@pytest.mark.parametrize(
    ("extra_args", "wait_ticks"),
    [
        ("", 89_472),
        (
            "-GCLK_FREQ_HZ=3686400 -GCLK_FREQ_HZ=460800000 -GSIM_TIMER_SPEEDUP=32'd3",
            384_000,
        ),
    ],
)
def test_uart_echo_build_wait_uses_simulated_uart_and_timer(
    monkeypatch: pytest.MonkeyPatch, extra_args: str, wait_ticks: int
) -> None:
    """Firmware wait follows the SoC UART and timer even with a faster CPU."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "sw/apps"))
    import compile_app

    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", extra_args)
    monkeypatch.setenv("FROST_CPU_PERIOD_PS", "1500")
    monkeypatch.setenv("FPGA_CPU_CLK_FREQ", "100000000")
    monkeypatch.delenv("EXTRA_CFLAGS", raising=False)

    def compile_fixture(*args: object, **kwargs: object) -> bool:
        assert os.environ["EXTRA_CFLAGS"] == (
            f"-DUART_ECHO_RX_TEST -DUART_ECHO_RX_WAIT_TICKS={wait_ticks}ull"
        )
        return True

    monkeypatch.setattr(compile_app, "compile_app", compile_fixture)
    runner = test_run_cocotb.CocotbRunner.for_test("uart_echo")
    try:
        assert runner._compile_app()
        assert "'" not in runner._verilator_extra_args_string()
        assert os.environ["EXTRA_CFLAGS"] == "-DUART_ECHO_RX_TEST"
    finally:
        runner.restore_environment()


@pytest.mark.parametrize(
    ("seed", "latency", "arguments", "external", "response_cycles"),
    [
        ("", None, (), "", 80),
        ("", "", (), "", 80),
        ("46543522440-test-verilator-63", None, (), "", 161),
        ("46543522440-test-verilator-63", "  ", (), "", 87),
        ("46543522440-test-verilator-63", "38", (), "", 45),
        ("46543522440-test-verilator-63", "38", ("-GDDR_MODEL_LATENCY=144",), "", 151),
        (
            "46543522440-test-verilator-63",
            "38",
            ("-GDDR_MODEL_LATENCY=144",),
            "-GDDR_MODEL_LATENCY=160 -GDDR_MODEL_LATENCY_JITTER=31 -GDDR_MODEL_REORDER=1",
            198,
        ),
        ("", "80", (), "-GDDR_MODEL_LATENCY=154 -GDDR_MODEL_REORDER=0", 154),
        (
            "",
            None,
            (),
            "-GDDR_MODEL_LATENCY=32'h10 -GDDR_MODEL_LATENCY_JITTER=8'd31 -GDDR_MODEL_REORDER=1'b1",
            54,
        ),
        ("", "32'h50", (), "", 80),
    ],
)
@pytest.mark.parametrize("mem_config", ("bram", "ddr"))
def test_irq_latency_build_uses_configured_memory_budget(
    monkeypatch: pytest.MonkeyPatch,
    seed: str,
    latency: str | None,
    arguments: tuple[str, ...],
    external: str,
    response_cycles: int,
    mem_config: str,
) -> None:
    """The program budget follows the effective DDR draw and explicit overrides."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "sw/apps"))
    import compile_app

    monkeypatch.setenv("FROST_DDR_MODEL_SEED", seed)
    monkeypatch.delenv("DDR_MODEL_LATENCY", raising=False)
    if latency is not None:
        monkeypatch.setenv("DDR_MODEL_LATENCY", latency)
    monkeypatch.setenv("FROST_COCOTB_MEM_CONFIG", mem_config)
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", external)
    monkeypatch.setenv("EXTRA_CFLAGS", "-DTRIALS=8")
    observed = []

    def compile_fixture(*args: object, **kwargs: object) -> bool:
        observed.append(os.environ["EXTRA_CFLAGS"])
        return True

    monkeypatch.setattr(compile_app, "compile_app", compile_fixture)
    runner = test_run_cocotb.CocotbRunner(
        "cocotb_tests.test_real_program", "frost", "irq_take_latency", arguments
    )
    try:
        assert runner._compile_app()
        ifill = response_cycles if mem_config == "ddr" else 80
        from irq_latency_limits import stream_limit

        timing = runner._irq_ddr_parameters()
        stream = stream_limit(
            timing["DDR_MODEL_LATENCY"],
            timing["DDR_MODEL_LATENCY_JITTER"],
            timing["DDR_MODEL_REORDER"],
            mem_config,
        )
        assert observed == [
            f"-DTRIALS=8 -DIRQ_DDR_RESPONSE_CYCLES={response_cycles} -DIRQ_IFILL_RESPONSE_CYCLES={ifill} -DSTREAM_LIMIT_CYCLES={stream}"
        ]
        environment = runner.setup_environment()
        if latency is not None:
            assert environment["DDR_MODEL_LATENCY"].isdigit()
        assert "'" not in environment["FROST_DDR_TIMING_ARGS"]
        assert os.environ["EXTRA_CFLAGS"] == "-DTRIALS=8"
    finally:
        runner.restore_environment()


@pytest.mark.parametrize(
    "value", ("-1", "32'hx", "8'shff", "0'h0", "8'h100", "4294967296", "80+1")
)
def test_irq_latency_rejects_unknown_or_overflowing_parameters(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """An unreadable memory configuration cannot silently enlarge the budget."""
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", f"-GDDR_MODEL_LATENCY={value}")
    runner = test_run_cocotb.CocotbRunner.for_test("irq_take_latency")
    try:
        with pytest.raises(ValueError):
            runner._irq_ddr_response_cycles()
    finally:
        runner.restore_environment()


@pytest.mark.parametrize(
    "override, expected",
    [
        ("2", 2),
        ("32'd4", 4),
        ("8", 8),
        ("3 -GL1D_STORE_RECORDS=4", 4),
        ("1", None),
        ("3", None),
        ("9", None),
    ],
)
def test_cluster_fixture_store_record_count(
    monkeypatch: pytest.MonkeyPatch, override: str, expected: int | None
) -> None:
    """Require a supported binary store-ring depth at the runner boundary."""
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", f"-GL1D_STORE_RECORDS={override}")
    runner = test_run_cocotb.CocotbRunner.for_test("coherence_cluster_misses")
    try:
        if expected is None:
            with pytest.raises(ValueError, match="L1D_STORE_RECORDS must be 2, 4 or 8"):
                runner.setup_environment()
        else:
            arguments = runner.setup_environment()["FROST_VERILATOR_EXTRA_ARGS"]
            records = [
                arg
                for arg in arguments.split()
                if arg.startswith("-GL1D_STORE_RECORDS=")
            ]
            assert records[-1] == f"-GL1D_STORE_RECORDS={expected}"
    finally:
        runner.restore_environment()


def test_irq_latency_replaces_owned_macros_without_losing_quoted_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated runner macros produce one definition and other flags survive."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "sw/apps"))
    import compile_app

    original = "-DTRIALS=8 -DNOTE='hello world' -DIRQ_DDR_RESPONSE_CYCLES=999 -D IRQ_DDR_RESPONSE_CYCLES=777 -DIRQ_IFILL_RESPONSE_CYCLES=666"
    monkeypatch.setenv("EXTRA_CFLAGS", original)
    monkeypatch.delenv("FROST_DDR_MODEL_SEED", raising=False)
    monkeypatch.delenv("DDR_MODEL_LATENCY", raising=False)
    monkeypatch.setenv(
        "FROST_VERILATOR_EXTRA_ARGS",
        "-GDDR_MODEL_LATENCY=32'hA0 -GDDR_MODEL_LATENCY_JITTER=31 -GDDR_MODEL_REORDER=1",
    )
    monkeypatch.setenv("FROST_COCOTB_MEM_CONFIG", "bram")
    seen = []

    def compile_fixture(*args: object, **kwargs: object) -> bool:
        seen.extend(shlex.split(os.environ["EXTRA_CFLAGS"]))
        return True

    monkeypatch.setattr(compile_app, "compile_app", compile_fixture)
    runner = test_run_cocotb.CocotbRunner.for_test("irq_take_latency")
    try:
        assert runner._compile_app()
        from irq_latency_limits import stream_limit

        assert seen == [
            "-DTRIALS=8",
            "-DNOTE=hello world",
            "-DIRQ_DDR_RESPONSE_CYCLES=198",
            "-DIRQ_IFILL_RESPONSE_CYCLES=80",
            f"-DSTREAM_LIMIT_CYCLES={stream_limit(160, 31, 1, 'bram')}",
        ]
        assert os.environ["EXTRA_CFLAGS"] == original
        assert (
            runner.setup_environment()["FROST_DDR_TIMING_ARGS"]
            == "-GDDR_MODEL_LATENCY=160 -GDDR_MODEL_LATENCY_JITTER=31 -GDDR_MODEL_REORDER=1"
        )
    finally:
        runner.restore_environment()


@pytest.mark.parametrize(
    "stream_flag", ("-DSTREAM_LIMIT_CYCLES=123", "-D STREAM_LIMIT_CYCLES=123")
)
def test_irq_latency_explicit_limits_allow_manual_memory_settings(
    monkeypatch: pytest.MonkeyPatch, stream_flag: str
) -> None:
    """Explicit caps bypass calibration while keeping other limit overrides."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "sw/apps"))
    import compile_app

    flags = f"{stream_flag} -DLIMIT_CYCLES=0 -DCHASE_LIMIT_CYCLES=77 -DMIXED_LIMIT_CYCLES=88"
    monkeypatch.setenv("EXTRA_CFLAGS", flags)
    monkeypatch.delenv("FROST_DDR_MODEL_SEED", raising=False)
    monkeypatch.setenv("DDR_MODEL_LATENCY", "161")
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", "")
    monkeypatch.setenv("FROST_COCOTB_MEM_CONFIG", "ddr")
    seen = []

    def compile_fixture(*args: object, **kwargs: object) -> bool:
        seen.extend(shlex.split(os.environ["EXTRA_CFLAGS"]))
        return True

    monkeypatch.setattr(compile_app, "compile_app", compile_fixture)
    runner = test_run_cocotb.CocotbRunner.for_test("irq_take_latency")
    try:
        assert runner._compile_app()
        assert seen == shlex.split(flags) + [
            "-DIRQ_DDR_RESPONSE_CYCLES=161",
            "-DIRQ_IFILL_RESPONSE_CYCLES=161",
        ]
        assert os.environ["EXTRA_CFLAGS"] == flags
    finally:
        runner.restore_environment()


@pytest.mark.parametrize("outcome", ("pass", "exit", "timeout"))
def test_arch_simulation_signature_and_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    outcome: str,
) -> None:
    """Arch runs name the signature's low-BRAM bytes and its file, and run once.

    The UART carries only the pass marker, so frost.sv's dropped-byte check
    stays on.
    """
    monkeypatch.setenv("SIM", "verilator")
    signature_file = tmp_path / "tests" / "arch_signature.txt"
    monkeypatch.setattr(test_arch_compliance, "TESTS_DIR", tmp_path / "tests")
    monkeypatch.setattr(test_arch_compliance, "ARCH_TEST_APP_DIR", tmp_path / "app")
    monkeypatch.setattr(test_arch_compliance, "SIGNATURE_FILE", signature_file)
    (tmp_path / "tests").mkdir()
    signature_file.write_text("stale\n")
    elves: list[Path] = []

    def signature_location(elf: Path) -> tuple[int, int]:
        elves.append(elf)
        return 0x3EC90, 0x1370

    monkeypatch.setattr(test_arch_compliance, "signature_location", signature_location)
    runner_class = test_run_cocotb.CocotbRunner
    monkeypatch.setattr(
        runner_class, "setup_environment", lambda _self: {"COCOTB_PLUSARGS": "+seed"}
    )
    monkeypatch.setattr(runner_class, "_verilator_needs_rebuild", lambda *_: False)
    monkeypatch.setattr(
        runner_class, "_update_verilator_toplevel_marker", lambda *_: None
    )
    environments: list[dict[str, str]] = []

    def simulation_run(
        _command: list[str], *, env: dict[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        environments.append(env)
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(
                ["make"], timeout, output=b"boot progress\n", stderr=b"worker stalled\n"
            )
        return subprocess.CompletedProcess(
            args=["make"],
            returncode=0 if outcome == "pass" else 2,
            stdout="boot progress\n",
            stderr="worker stalled\n",
        )

    monkeypatch.setattr(test_arch_compliance, "run_in_process_group", simulation_run)

    result = test_arch_compliance.run_simulation()
    assert (result is None) == (outcome == "timeout")
    if result is not None:
        assert result.returncode == (0 if outcome == "pass" else 2)
    output = capsys.readouterr().out
    if outcome != "pass":
        assert "boot progress" in output
        assert "worker stalled" in output

    assert elves == [tmp_path / "app" / "sw.elf"]
    assert not signature_file.exists()
    assert [
        (
            env["FROST_ARCH_SIGNATURE"],
            env["FROST_ARCH_SIGNATURE_FILE"],
            env["COCOTB_NUM_RUNS"],
            env["COCOTB_PLUSARGS"],
        )
        for env in environments
    ] == [("0x3ec90:0x1370", str(signature_file), "1", "+seed")]


def test_run_in_process_group_returns_output() -> None:
    """A command that finishes in time returns its exit code and output."""
    result = test_run_cocotb.run_in_process_group(
        ["bash", "-c", "echo out; echo err >&2; exit 3"], env=os.environ, timeout=30
    )
    assert result.returncode == 3
    assert result.stdout == "out\n"
    assert result.stderr == "err\n"


@pytest.mark.parametrize("binary_output", (False, True))
def test_riscv_timeout_keeps_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    binary_output: bool,
) -> None:
    """A simulator timeout prints partial output and removes image links."""
    monkeypatch.setenv("SIM", "verilator")
    monkeypatch.setattr(test_riscv_tests, "TESTS_DIR", tmp_path)
    monkeypatch.setattr(test_riscv_tests, "RISCV_TESTS_APP_DIR", tmp_path / "app")
    runner_class = test_run_cocotb.CocotbRunner
    monkeypatch.setattr(runner_class, "setup_environment", lambda _: {})
    monkeypatch.setattr(runner_class, "_verilator_needs_rebuild", lambda *_: False)

    def timeout(*_: object, **__: object) -> subprocess.CompletedProcess[str]:
        stdout = "boot progress\n"
        stderr = "worker stalled\n"
        raise subprocess.TimeoutExpired(
            ["make"],
            7200,
            output=stdout.encode() if binary_output else stdout,
            stderr=stderr.encode() if binary_output else stderr,
        )

    monkeypatch.setattr(test_riscv_tests, "run_in_process_group", timeout)
    original_directory = Path.cwd()
    assert test_riscv_tests.run_simulation("verilator") is None
    output = capsys.readouterr().out
    assert "boot progress" in output
    assert "worker stalled" in output
    assert Path.cwd() == original_directory
    assert not any(tmp_path.iterdir())


def test_run_in_process_group_kills_grandchildren_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A timeout kills the command's whole process group, not just its shell."""
    pid_file = tmp_path / "child.pid"
    communicate = subprocess.Popen.communicate
    child_fd: int | None = None

    def time_out_after_spawn(
        process: subprocess.Popen[str],
        input: str | None = None,
        timeout: float | None = None,
    ) -> tuple[str, str]:
        nonlocal child_fd
        if child_fd is not None:
            return communicate(process, input, timeout=60)
        assert timeout == 1
        assert process.stdout is not None
        assert select.select([process.stdout], [], [], 60)[0], "no child PID"
        assert process.stdout.readline() == "ready\n"
        child_fd = os.pidfd_open(int(pid_file.read_text()))
        raise subprocess.TimeoutExpired(process.args, timeout)

    monkeypatch.setattr(subprocess.Popen, "communicate", time_out_after_spawn)
    try:
        with pytest.raises(subprocess.TimeoutExpired) as expired:
            test_run_cocotb.run_in_process_group(
                [
                    "bash",
                    "-c",
                    "sleep 120 </dev/null >/dev/null 2>&1 & "
                    'echo "$!" > "$1"; echo ready; wait',
                    "launcher",
                    str(pid_file),
                ],
                env=os.environ,
                timeout=1,
            )
        assert expired.value.timeout == 1
        assert child_fd is not None
        assert select.select([child_fd], [], [], 30)[0], (
            "grandchild survived the timeout"
        )
    finally:
        if child_fd is not None:
            with contextlib.suppress(ProcessLookupError):
                signal.pidfd_send_signal(child_fd, signal.SIGKILL)
            os.close(child_fd)


@pytest.mark.parametrize(
    "target,args,message",
    [
        ("vec_perf_bench_v128", ["--random-seed", "73"], "COCOTB_RANDOM_SEED"),
        (
            "vec_perf_bench_shapes_v512",
            ["--seed-sweep", "2"],
            "fixed COCOTB_RANDOM_SEED",
        ),
        (
            "coherence_stale_line",
            ["--testcase", "zero_push_before_prefetch_decision"],
            "COCOTB_TEST_FILTER",
        ),
        (
            "coherence_stale_line",
            ["--testcase", "other", "--seed-sweep", "2"],
            "COCOTB_TEST_FILTER",
        ),
        ("cdb_arbiter", ["--seed-sweep", "0"], "positive integer"),
    ],
)
def test_cli_rejects_an_unavailable_selection_before_running(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: str,
    args: list[str],
    message: str,
) -> None:
    """Reject conflicting arguments without compiling, drawing seeds or launching."""

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("selection should have failed before starting work")

    monkeypatch.setattr(sys, "argv", ["runner", target, *args])
    monkeypatch.setattr(test_run_cocotb.random, "sample", unexpected)
    runner = test_run_cocotb.CocotbRunner
    monkeypatch.setattr(runner, "run_simulation", unexpected)
    monkeypatch.setattr(runner, "_compile_app", unexpected)
    monkeypatch.setattr(os, "environ", os.environ.copy())
    with pytest.raises(SystemExit) as stopped:
        test_run_cocotb.main()
    assert stopped.value.code == 2
    output = capsys.readouterr()
    assert message in output.err
    assert "Seed Sweep" not in output.out


@pytest.mark.parametrize(
    "target,key,conflict",
    [
        ("vec_perf_bench_v128", "COCOTB_RANDOM_SEED", "73"),
        (
            "coherence_stale_line",
            "COCOTB_TEST_FILTER",
            "zero_push_before_prefetch_decision$",
        ),
    ],
)
def test_registry_selection_is_never_substituted(
    monkeypatch: pytest.MonkeyPatch, target: str, key: str, conflict: str
) -> None:
    """Reject conflicting environment values without leaking any registry changes."""
    runner = test_run_cocotb.CocotbRunner
    pinned = dict(test_run_cocotb.TEST_REGISTRY[target].extra_env)[key]
    monkeypatch.setenv(key, conflict)
    before = dict(os.environ)
    with pytest.raises(test_run_cocotb.SelectionError, match=key):
        runner.for_test(target)
    assert dict(os.environ) == before

    monkeypatch.setenv(key, pinned)
    selected = runner.for_test(target)
    try:
        assert selected.setup_environment()[key] == pinned
    finally:
        selected.restore_environment()


@pytest.mark.parametrize(
    "testcase",
    (
        "test_fast_overlap|test_held_channel",
        "(?# pick cases)(?i)TEST_FAST_OVERLAP|test_held_channel",
        "(?# escaped newline\\\n)(?i)TEST_FAST_OVERLAP|test_held_channel",
        "(?x) # pick cases\n (?i)TEST_FAST_OVERLAP|test_held_channel # end",
        "(?i:TEST_FAST_OVERLAP)|test_held_channel",
    ),
)
def test_cocotb_cli_anchors_each_testcase_alternative(
    monkeypatch: pytest.MonkeyPatch, testcase: str
) -> None:
    """A testcase regex must match a name ending at any of its alternatives."""
    runner = test_run_cocotb.CocotbRunner
    monkeypatch.setattr(sys, "argv", ["runner", "cdb_arbiter", "--testcase", testcase])
    monkeypatch.setattr(os, "environ", os.environ.copy())

    def simulate(
        self: test_run_cocotb.CocotbRunner, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        pattern = re.compile(self.setup_environment()["COCOTB_TEST_FILTER"])
        assert pattern.search("cocotb_tests.test_fast_overlap")
        assert pattern.search("cocotb_tests.test_held_channel")
        assert not pattern.search(
            "cocotb_tests.test_fast_overlap_and_stale_mmio_cached_payload"
        )
        if testcase.startswith("(?i:"):
            assert not pattern.search("cocotb_tests.TEST_HELD_CHANNEL")
        return subprocess.CompletedProcess(args=[], returncode=0)

    monkeypatch.setattr(runner, "run_simulation", simulate)
    monkeypatch.setattr(runner, "check_for_failures", lambda *_: False)
    test_run_cocotb.main()


def test_cocotb_cli_accepts_existing_grouped_filter_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit regex identical to a grouped registry pin can still run."""
    runner = test_run_cocotb.CocotbRunner
    testcase = "(test_first|test_second)"
    pinned = f"{testcase}$"
    config = test_run_cocotb.TEST_REGISTRY["cdb_arbiter"]
    monkeypatch.setitem(
        test_run_cocotb.TEST_REGISTRY,
        "cdb_arbiter",
        replace(config, extra_env=(("COCOTB_TEST_FILTER", pinned),)),
    )
    monkeypatch.setattr(sys, "argv", ["runner", "cdb_arbiter", "--testcase", testcase])
    monkeypatch.setattr(os, "environ", os.environ.copy())

    def simulate(
        self: test_run_cocotb.CocotbRunner, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        assert self.setup_environment()["COCOTB_TEST_FILTER"] == pinned
        return subprocess.CompletedProcess(args=[], returncode=0)

    monkeypatch.setattr(runner, "run_simulation", simulate)
    monkeypatch.setattr(runner, "check_for_failures", lambda *_: False)
    test_run_cocotb.main()


def test_testcase_overrides_inherited_filter_for_report_validation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The XML check observes the explicit filter and restores the inherited one."""
    monkeypatch.setenv("COCOTB_TEST_FILTER", "unrelated$")
    report_path = tmp_path / "results.xml"
    monkeypatch.setenv("COCOTB_RESULTS_FILE", str(report_path))
    runner = test_run_cocotb.CocotbRunner.for_test(
        "cdb_arbiter", testcase="first|second"
    )
    runner.test_directory = tmp_path
    monkeypatch.setattr(runner, "_verilator_needs_rebuild", lambda _path: False)

    def simulate(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        report_path.write_text('<testsuite><testcase name="first"/></testsuite>')
        return subprocess.CompletedProcess(args=[], returncode=0)

    monkeypatch.setattr(subprocess, "run", simulate)
    try:
        assert runner.run_simulation().returncode == 0
    finally:
        runner.restore_environment()
    assert os.environ["COCOTB_TEST_FILTER"] == "unrelated$"


def test_seed_worker_anchors_each_testcase_alternative(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The seed worker passes the full anchored regex to its simulation."""
    runner = test_run_cocotb.CocotbRunner
    monkeypatch.setattr(os, "environ", os.environ.copy())

    def simulate(
        self: test_run_cocotb.CocotbRunner, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        pattern = re.compile(self.setup_environment()["COCOTB_TEST_FILTER"])
        assert pattern.search("module.first")
        assert pattern.search("module.second")
        assert not pattern.search("module.first_suffix")
        return subprocess.CompletedProcess(args=[], returncode=0)

    monkeypatch.setattr(runner, "run_simulation", simulate)
    monkeypatch.setattr(runner, "check_for_failures", lambda *_: False)
    _, passed, error = test_run_cocotb._run_single_seed(
        "cdb_arbiter", 123, "first|second", str(tmp_path), None
    )
    assert passed, error


@pytest.mark.parametrize("testcase", ("chosen", "(chosen|another)", "-chosen"))
@pytest.mark.parametrize("original_filter", (None, "other$"))
@pytest.mark.parametrize("fail_first", (False, True))
def test_seed_sweep_keeps_each_result_and_restores_environment(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    testcase: str,
    fail_first: bool,
    original_filter: str | None,
) -> None:
    """Keep every result, apply the testcase and restore the environment."""
    from concurrent.futures import Future

    class _InlineExecutor:
        def __init__(self, max_workers: int) -> None:
            del max_workers

        def __enter__(self) -> "_InlineExecutor":
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def submit(
            self, function: Callable[..., object], *args: object
        ) -> Future[object]:
            del function
            passed = bool(worker_settings) or not fail_first
            worker_settings.append(
                (
                    os.environ.get("NUMBER_OF_CPU_CORES"),
                    os.environ.get("COCOTB_TEST_FILTER"),
                )
            )
            future: Future[object] = Future()
            future.set_result((args[1], passed, "" if passed else "failure"))
            return future

    worker_settings: list[tuple[str | None, str | None]] = []

    pinned = f"{testcase}$"
    config = test_run_cocotb.CocotbRunConfig(
        python_test_module="cocotb_tests.sweep_probe",
        hdl_toplevel_module="sweep_probe",
        extra_env=(("FROST_SWEEP_ENV_PROBE", "set"), ("COCOTB_TEST_FILTER", pinned)),
    )
    monkeypatch.setitem(test_run_cocotb.TEST_REGISTRY, "sweep_probe", config)
    monkeypatch.setattr(test_run_cocotb, "ProcessPoolExecutor", _InlineExecutor)
    monkeypatch.delenv("FROST_SWEEP_ENV_PROBE", raising=False)
    monkeypatch.delenv("NUMBER_OF_CPU_CORES", raising=False)
    monkeypatch.delenv("FROST_DDR_MODEL_SEED", raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    monkeypatch.setattr(test_run_cocotb.random, "sample", lambda *_: [123, 456])
    if original_filter is None:
        monkeypatch.delenv("COCOTB_TEST_FILTER", raising=False)
    else:
        monkeypatch.setenv("COCOTB_TEST_FILTER", original_filter)

    report = test_run_cocotb.run_seed_sweep(
        "sweep_probe", num_seeds=2, testcase=testcase
    )

    assert report["total"] == len(report["details"]) == 2
    assert report["failed"] == int(fail_first)
    assert report["passed"] == 2 - int(fail_first)
    assert "FROST_SWEEP_ENV_PROBE" not in os.environ
    # The two workers split the eight cores for their builds, and the
    # setting ends with the sweep.
    assert worker_settings == [("4", pinned), ("4", pinned)]
    assert "NUMBER_OF_CPU_CORES" not in os.environ
    assert os.environ.get("COCOTB_TEST_FILTER") == original_filter
    if fail_first:
        output = capsys.readouterr().out
        replay = next(
            line.lstrip()
            for line in output.splitlines()
            if line.lstrip().startswith("./test_run_cocotb.py")
        )
        subprocess.run(
            ["bash", "-n"],
            input=replay + "\n",
            text=True,
            capture_output=True,
            check=True,
        )
        executable, *args = shlex.split(replay)
        assert executable == "./test_run_cocotb.py"
        parser = argparse.ArgumentParser()
        parser.add_argument("target")
        parser.add_argument("--testcase")
        parser.add_argument("--random-seed", type=int)
        selection = parser.parse_args(args)
        assert (selection.target, selection.testcase, selection.random_seed) == (
            "sweep_probe",
            testcase,
            123,
        )


@pytest.mark.parametrize("testcase", (None, "other"))
def test_seed_sweep_rejects_an_invalid_effective_filter(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    testcase: str | None,
) -> None:
    """Reject the effective testcase before drawing seeds or announcing a sweep."""
    target = "coherence_stale_line"
    key = "COCOTB_TEST_FILTER"
    pinned = dict(test_run_cocotb.TEST_REGISTRY[target].extra_env)[key]
    original = "other$" if testcase is None else pinned
    monkeypatch.setenv(key, original)
    monkeypatch.setattr(
        test_run_cocotb.random, "sample", lambda *_: pytest.fail("drew a seed")
    )
    with pytest.raises(test_run_cocotb.SelectionError, match=key):
        test_run_cocotb.run_seed_sweep(target, num_seeds=2, testcase=testcase)
    assert "Seed Sweep:" not in capsys.readouterr().out
    assert os.environ[key] == original


def test_seed_sweep_api_rejects_empty_runs() -> None:
    """A caller must request at least one result."""
    with pytest.raises(test_run_cocotb.SelectionError, match="positive integer"):
        test_run_cocotb.run_seed_sweep("cdb_arbiter", num_seeds=0, max_workers=1)


@pytest.mark.parametrize(
    ("count", "seed_args", "diagnostic"),
    (
        ("-1", [], "requires a positive integer"),
        ("0", [], "requires a positive integer"),
        ("0", ["--random-seed", "123"], "requires a positive integer"),
        ("1", ["--random-seed", "123"], "are mutually exclusive"),
    ),
)
def test_cocotb_cli_rejects_invalid_sweep_options(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    count: str,
    seed_args: list[str],
    diagnostic: str,
) -> None:
    """A bad sweep request cannot fall through to a single simulation."""
    monkeypatch.setattr(
        sys,
        "argv",
        ["test_run_cocotb.py", "cdb_arbiter", "--seed-sweep", count, *seed_args],
    )
    monkeypatch.setattr(
        test_run_cocotb.CocotbRunner,
        "for_test",
        lambda *_: pytest.fail("started one run"),
    )
    monkeypatch.setattr(
        test_run_cocotb, "run_seed_sweep", lambda **_: pytest.fail("started a sweep")
    )

    with pytest.raises(SystemExit) as error:
        test_run_cocotb.main()

    assert error.value.code == 2
    assert diagnostic in capsys.readouterr().err


def test_coverage_runs_rebuild_and_write_a_file_each(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """FROST_COVERAGE changes the build and names one coverage file per run."""
    monkeypatch.delenv("FROST_DDR_MODEL_SEED", raising=False)
    monkeypatch.delenv("FROST_COCOTB_MEM_CONFIG", raising=False)
    monkeypatch.delenv("FROST_COVERAGE_FILE", raising=False)
    monkeypatch.delenv("FROST_COVERAGE", raising=False)
    monkeypatch.delenv("FROST_COVERAGE_TOGGLE", raising=False)
    monkeypatch.delenv("FROST_NIC_MAC_CLOCKS", raising=False)
    monkeypatch.setenv("FROST_COVERAGE_DIR", str(tmp_path / "coverage"))
    with contextlib.ExitStack() as stack:
        runner = test_run_cocotb.CocotbRunner.for_test("dma_torture")
        stack.callback(runner.restore_environment)
        plain_signature = runner._verilator_build_signature()
        assert "FROST_COVERAGE_FILE" not in runner.setup_environment()

        monkeypatch.setenv("FROST_COVERAGE", "1")
        assert "FROST_COVERAGE=1" in runner._verilator_build_signature()
        assert runner._verilator_build_signature() != plain_signature
        signatures = set()
        for mode in ("0", "1", "control"):
            monkeypatch.setenv("FROST_COVERAGE_TOGGLE", mode)
            signatures.add(runner._verilator_build_signature())
        assert len(signatures) == 3
        first = Path(runner.setup_environment()["FROST_COVERAGE_FILE"])
        assert first == tmp_path / "coverage" / "dma_torture_bram.dat"
        first.write_text("written by the first run")
        second = Path(runner.setup_environment()["FROST_COVERAGE_FILE"])
        assert second == tmp_path / "coverage" / "dma_torture_bram-2.dat"

        unit_bench = test_run_cocotb.CocotbRunner.for_test("load_queue")
        stack.callback(unit_bench.restore_environment)
        assert unit_bench.coverage_label == "load_queue"
        monkeypatch.setattr(test_run_cocotb, "REPOSITORY_ROOT", tmp_path)
        monkeypatch.setenv("FROST_COVERAGE_DIR", "relative/runs")
        assert test_run_cocotb.coverage_file("a b/c") == (
            tmp_path / "relative" / "runs" / "a_b_c.dat"
        )
    assert "FROST_NIC_MAC_CLOCKS" not in os.environ


def test_calibration_test_limits_the_capture_to_one_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FROST_CALIBRATION_TEST keeps the capture's files from the other tests."""
    monkeypatch.delenv("FROST_DDR_MODEL_SEED", raising=False)
    monkeypatch.delenv("FROST_COVERAGE", raising=False)
    monkeypatch.delenv("FROST_CALIBRATION_TEST", raising=False)
    monkeypatch.delenv("COCOTB_NUM_RUNS", raising=False)
    monkeypatch.delenv("FROST_NIC_MAC_CLOCKS", raising=False)
    # coremark_profile's registry entry sets this when its runner is made.
    monkeypatch.setenv("FROST_EXPECT_PERF_COUNTERS", "")
    outputs = test_run_cocotb.CALIBRATION_OUTPUT_VARIABLES
    for name in outputs:
        monkeypatch.setenv(name, f"tests/calibration/{name}")
    with contextlib.ExitStack() as stack:
        coremark = test_run_cocotb.CocotbRunner.for_test("coremark")
        stack.callback(coremark.restore_environment)
        profile = test_run_cocotb.CocotbRunner.for_test("coremark_profile")
        stack.callback(profile.restore_environment)
        assert all(name in profile.setup_environment() for name in outputs)

        monkeypatch.setenv("FROST_CALIBRATION_TEST", "coremark")
        assert all(name in coremark.setup_environment() for name in outputs)
        assert not any(name in profile.setup_environment() for name in outputs)
        assert all(os.environ[name] for name in outputs)
    assert "COCOTB_NUM_RUNS" not in os.environ
    assert "FROST_NIC_MAC_CLOCKS" not in os.environ


def test_bf16_ownership_monitor() -> None:
    """Bind the integrated assertions only in the matching width and profile."""
    monitor = test_run_cocotb.REPOSITORY_ROOT / "formal/bf16_retire.sv"
    owners = [
        name
        for name, cfg in test_run_cocotb.TEST_REGISTRY.items()
        if str(monitor) in cfg.verilator_extra_args
    ]
    assert owners == ["vec_bf16_test_rolling_v256"]
    config = test_run_cocotb.TEST_REGISTRY[owners[0]]
    assert config.app_name == "vec_bf16_test"
    assert {
        "--assert",
        "-GVECTOR=1",
        "-GVLEN=256",
        "-DFROST_VECTOR_BF16_ROLLING=1",
        "-DFROST_VECTOR_ZVFBFWMA=1",
    } <= set(config.verilator_extra_args)
    assert "-DFROST_VECTOR_ZVFBFWMA=1" in dict(config.extra_env)["EXTRA_CFLAGS"].split()


def test_real_programs_with_the_same_build_are_collected_together() -> None:
    """Each Verilator argument set is one run of the collection order."""
    arguments = [
        test_run_cocotb.TEST_REGISTRY[name].verilator_extra_args
        for name in test_run_cocotb.REAL_PROGRAM_TESTS
    ]
    changes = [arguments[0]] + [
        current
        for previous, current in zip(arguments, arguments[1:], strict=False)
        if current != previous
    ]
    assert len(changes) == len(set(changes))
    registered = [
        name
        for name, config in test_run_cocotb.TEST_REGISTRY.items()
        if config.app_name is not None and config.include_in_pytest
    ]
    for build in set(arguments):
        assert [
            name
            for name in test_run_cocotb.REAL_PROGRAM_TESTS
            if test_run_cocotb.TEST_REGISTRY[name].verilator_extra_args == build
        ] == [
            name
            for name in registered
            if test_run_cocotb.TEST_REGISTRY[name].verilator_extra_args == build
        ]


def test_rerun_setting_reaches_the_bench(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both the rerun flag and an explicit run count can select one run."""
    monkeypatch.delenv("COCOTB_NUM_RUNS", raising=False)
    config = test_run_cocotb.CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="hello_world",
    )
    twice = test_run_cocotb.CocotbRunner.from_config(config)
    twice.restore_environment()
    once = test_run_cocotb.CocotbRunner.from_config(
        replace(config, rerun_after_reset=False)
    )
    once.restore_environment()
    assert "COCOTB_NUM_RUNS" not in dict(twice.extra_env)
    assert dict(once.extra_env)["COCOTB_NUM_RUNS"] == "1"
    assert "COCOTB_NUM_RUNS" not in os.environ

    # DDR forces one run regardless of the entry's override.
    monkeypatch.setenv("FROST_COCOTB_MEM_CONFIG", "bram")
    monkeypatch.setenv("COCOTB_NUM_RUNS", "3")
    explicit = test_run_cocotb.CocotbRunner.from_config(
        replace(config, extra_env=(("COCOTB_NUM_RUNS", "1"),))
    )
    try:
        assert explicit.setup_environment()["COCOTB_NUM_RUNS"] == "1"
    finally:
        explicit.restore_environment()


def test_single_run_entries_are_the_ones_tests_readme_lists() -> None:
    """The table of applications that run once matches the registry."""
    readme = (Path(test_run_cocotb.__file__).parent / "README.md").read_text()
    table = readme.split("| Entries that run once | Reason |", 1)[1].split("\n\n", 1)[0]
    single = {
        name
        for name, config in test_run_cocotb.TEST_REGISTRY.items()
        if config.app_name is not None
        and config.include_in_pytest
        and (
            not config.rerun_after_reset
            or dict(config.extra_env).get("COCOTB_NUM_RUNS") == "1"
        )
        and not name.startswith("vec_string_")
    }
    assert set(re.findall(r"`([a-z0-9_]+)`", table)) == single
    # The bounded string programs are one family, named by pattern in the table.
    strings = {
        name
        for name, config in test_run_cocotb.TEST_REGISTRY.items()
        if config.app_name == "vec_string_sweep"
    }
    assert strings == {
        part.test_name(vlen)
        for part in test_run_cocotb.STRING_SHARDS
        for vlen in (128, 256, 512)
    }
    assert all(
        not test_run_cocotb.TEST_REGISTRY[name].rerun_after_reset for name in strings
    )
    assert (
        "`vec_string_<part>_v128`, `vec_string_<part>_v256`, `vec_string_<part>_v512`"
        in table
    )


@pytest.mark.parametrize("clock_override", (None, "0", "1"))
def test_nic_clock_setting_reaches_the_bench(
    monkeypatch: pytest.MonkeyPatch, clock_override: str | None
) -> None:
    """The registry supplies a default and respects explicit clock settings."""
    monkeypatch.delenv("FROST_NIC_MAC_CLOCKS", raising=False)
    if clock_override is not None:
        monkeypatch.setenv("FROST_NIC_MAC_CLOCKS", clock_override)
    config = test_run_cocotb.CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="hello_world",
    )
    clocked = test_run_cocotb.CocotbRunner.from_config(config)
    clocked.restore_environment()
    unclocked = test_run_cocotb.CocotbRunner.from_config(
        replace(config, nic_mac_clocks=False)
    )
    assert os.environ["FROST_NIC_MAC_CLOCKS"] == (clock_override or "0")
    unclocked.restore_environment()
    assert "FROST_NIC_MAC_CLOCKS" not in dict(clocked.extra_env)
    assert os.environ.get("FROST_NIC_MAC_CLOCKS") == clock_override


@pytest.mark.parametrize(
    ("module", "app_directory", "arguments"),
    (
        (test_arch_compliance, "ARCH_TEST_APP_DIR", ()),
        (test_riscv_tests, "RISCV_TESTS_APP_DIR", ("verilator",)),
        (test_riscv_torture, "TORTURE_APP_DIR", ("verilator",)),
    ),
)
@pytest.mark.parametrize("clock_override", (None, "0", "1"))
def test_isa_runners_default_to_no_nic_clocks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    module: ModuleType,
    app_directory: str,
    arguments: tuple[str, ...],
    clock_override: str | None,
) -> None:
    """Each ISA runner passes the default or explicit setting to the bench."""
    monkeypatch.setenv("SIM", "verilator")
    environment = {}
    if clock_override is not None:
        environment["FROST_NIC_MAC_CLOCKS"] = clock_override
    runner_class = test_run_cocotb.CocotbRunner
    monkeypatch.setattr(runner_class, "setup_environment", lambda _: dict(environment))
    monkeypatch.setattr(runner_class, "_verilator_needs_rebuild", lambda *_: False)
    monkeypatch.setattr(
        runner_class, "_update_verilator_toplevel_marker", lambda *_: None
    )
    launcher = test_riscv_tests if module is test_riscv_torture else module
    monkeypatch.setattr(launcher, "TESTS_DIR", tmp_path)
    monkeypatch.setattr(module, app_directory, tmp_path / "app")
    monkeypatch.setattr(test_arch_compliance, "SIGNATURE_FILE", tmp_path / "signature")
    monkeypatch.setattr(test_arch_compliance, "signature_location", lambda _: (0, 4))

    def simulate(
        *_: object, env: dict[str, str], **__: object
    ) -> subprocess.CompletedProcess[str]:
        assert env["FROST_NIC_MAC_CLOCKS"] == (clock_override or "0")
        return subprocess.CompletedProcess(["make"], 0, "", "")

    monkeypatch.setattr(launcher, "run_in_process_group", simulate)
    assert module.run_simulation(*arguments).returncode == 0


def test_applications_that_name_the_nic_keep_its_clocks() -> None:
    """An application whose sources use the NIC's registers keeps the MAC clocks."""
    apps = Path(test_run_cocotb.__file__).resolve().parent.parent / "sw" / "apps"
    for name, config in test_run_cocotb.TEST_REGISTRY.items():
        if config.app_name is None or config.nic_mac_clocks:
            continue
        app_directory = apps / test_run_cocotb.app_build_directory_name(config.app_name)
        for source in sorted(app_directory.iterdir()):
            if source.suffix not in (".c", ".h", ".S") or source.name == "sw.S":
                continue
            text = source.read_text(errors="replace")
            assert not re.search(
                r"\bnic\.h\b|\bNIC_(BASE|ADDR)\b|\b0x4003_?0[0-9A-Fa-f]{3}", text
            ), f"{name} runs without the NIC's MAC clocks but {source} uses the NIC"


def test_riscv_benchmark_job_limits_exceed_simulation_limits() -> None:
    """Each benchmark job outlasts the simulations it runs by the setup time."""
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_text())
    job = workflow["jobs"]["test-riscv-benchmarks"]
    assert job["timeout-minutes"] == "${{ matrix.timeout_minutes }}"
    entries = job["strategy"]["matrix"]["include"]
    assert sorted(
        (entry["mem_config"], name)
        for entry in entries
        for name in entry["benchmarks"].split()
    ) == sorted(
        (tier, name) for tier in ("bram", "ddr") for name in test_riscv_tests.BENCHMARKS
    )
    for entry in entries:
        names = entry["benchmarks"].split()
        longest = max(
            test_riscv_tests.BENCHMARK_TIMEOUT_SECONDS.get(
                name, test_riscv_tests.DEFAULT_BENCHMARK_TIMEOUT_SECONDS
            )
            for name in names
        )
        assert entry["timeout_minutes"] <= 300
        assert entry["timeout_minutes"] * 60 >= longest + 300, entry
        if len(names) > 1:
            assert "mm" not in names


def test_failed_clean_cannot_reuse_stale_binary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A successful preceding build is no reason to proceed after a failed clean."""
    monkeypatch.setattr(test_riscv_tests, "RISCV_TESTS_APP_DIR", tmp_path)
    (tmp_path / "sw.elf").write_bytes(b"previous benchmark")
    (tmp_path / "Makefile").write_text("clean:\n\tfalse\n")
    with pytest.raises(subprocess.CalledProcessError):
        test_riscv_tests.compile_benchmark("multiply")


def test_skipped_xml_cases_do_not_count_as_passes(tmp_path: Path) -> None:
    """A mixed bench can pass only with evidence of the applicable case."""
    path = tmp_path / "results.xml"
    path.write_text(
        '<testsuite><testcase name="active"/><testcase name="inactive">'
        "<skipped/></testcase></testsuite>"
    )
    test_run_cocotb.check_simulation_report(path, ("active",))
    with pytest.raises(RuntimeError):
        test_run_cocotb.check_simulation_report(path, ("inactive",))


@pytest.mark.parametrize(
    ("required", "session", "gdb", "outcome"),
    [
        (False, "skipped", "skipped", "skip"),
        (False, "passed", "skipped", "pass"),
        (False, "failure", "skipped", "fail"),
        (True, "skipped", "skipped", "fail"),
        (True, "failure", "failure", "fail"),
        (True, "passed", "skipped", "fail"),
        (True, "passed", "passed", "pass"),
    ],
)
def test_openocd_xml_outcome(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    required: bool,
    session: str,
    gdb: str,
    outcome: str,
) -> None:
    """Propagate an optional skip and require both sessions in CI."""
    runner = test_run_cocotb.CocotbRunner.for_test("debug_openocd_test")
    runner.test_directory = tmp_path
    runner.app_name = None
    monkeypatch.setattr(
        runner,
        "setup_environment",
        lambda: {"FROST_REQUIRE_OPENOCD": str(int(required))},
    )
    monkeypatch.setattr(runner, "_verilator_needs_rebuild", lambda _: False)
    monkeypatch.setattr(runner, "_update_verilator_toplevel_marker", lambda _: None)
    monkeypatch.setattr(test_run_cocotb.CocotbRunner, "for_test", lambda _: runner)

    def simulate(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        cases = ""
        for name, status in (("test_debug_openocd", session), ("test_debug_gdb", gdb)):
            child = "" if status == "passed" else f"<{status}/>"
            cases += f'<testcase name="{name}">{child}</testcase>'
        (tmp_path / "results.xml").write_text(f"<testsuite>{cases}</testsuite>")
        return subprocess.CompletedProcess(["make"], 0)

    monkeypatch.setattr(subprocess, "run", simulate)
    if outcome == "pass":
        test_run_cocotb.run_test("debug_openocd_test")
    else:
        with pytest.raises(
            pytest.skip.Exception if outcome == "skip" else RuntimeError
        ):
            test_run_cocotb.run_test("debug_openocd_test")


def test_app_uses_effective_simulator_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Apply registry pins, then user overrides, for the duration of the build."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "sw/apps"))
    import compile_app

    monkeypatch.setenv("DDR_MODEL_BYTES", "67108864")
    monkeypatch.delenv("SIM_MEM_SIZE_BYTES", raising=False)
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", "-GDDR_MODEL_BYTES=268435456")

    def compile_fixture(*args: object, **kwargs: object) -> bool:
        assert kwargs["simulation_memory"] == {
            "DDR_MODEL_BYTES": 268435456,
            "SIM_MEM_SIZE_BYTES": 262144,
            "sparse_capacity_bits": 33,
            "FROST_RVY": 1,
            "FROST_RVY_HYBRID": 1,
            "FROST_RVY_EXTERNAL_TAGS": 0,
        }
        return True

    monkeypatch.setattr(compile_app, "compile_app", compile_fixture)
    runner = test_run_cocotb.CocotbRunner(
        "cocotb_tests.test_real_program",
        "frost",
        "hello_world",
        (
            "-GDDR_MODEL_BYTES=134217728",
            "-GMEM_SIZE_BYTES=262144",
            "-DFROST_WIDE_DDR_TEST",
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=33",
        ),
    )
    try:
        assert runner._compile_app()
        assert os.environ["DDR_MODEL_BYTES"] == "67108864"
        assert "SIM_MEM_SIZE_BYTES" not in os.environ
    finally:
        runner.restore_environment()


def test_application_snapshot_leaves_out_documentation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A simulation gets every file beside its program except Markdown."""
    application = tmp_path / "sw/apps/hello_world"
    (application / "build").mkdir(parents=True)
    for name in ("README.md", "hello_world.c", "sw.mem"):
        (application / name).write_text(name)
    monkeypatch.setenv("FROST_COCOTB_LOCK_DIR", str(tmp_path / "locks"))
    monkeypatch.setenv("FROST_COCOTB_WORK_DIR", str(tmp_path / "work"))
    runner = test_run_cocotb.CocotbRunner(
        "cocotb_tests.test_real_program", "frost", "hello_world"
    )
    runner.repository_root_directory = tmp_path
    monkeypatch.setattr(runner, "_compile_app", lambda: True)

    assert runner._compile_app_isolated()
    snapshot = tmp_path / "work/apps/hello_world"
    assert {path.name for path in snapshot.iterdir()} == {"hello_world.c", "sw.mem"}
    assert runner._get_program_memory_file() == "apps/hello_world/sw.mem"


@pytest.mark.parametrize(
    ("arguments", "enabled"),
    [
        ((), False),
        (("-DFROST_RVY=1", "-DFROST_RVY_HYBRID=1"), True),
        (
            ("-DFROST_ENABLE_FD=0", "+define+A=2+FROST_RVY=1", "-DFROST_RVY_HYBRID=1"),
            True,
        ),
        (("+define+FROST_RVY=1+FROST_RVY_HYBRID=1",), True),
    ],
)
def test_rvy_design_enabled_reads_the_define(
    arguments: tuple[str, ...], enabled: bool
) -> None:
    """RVY is on exactly when FROST_RVY is defined as 1."""
    assert test_run_cocotb.rvy_design_enabled(arguments) is enabled


@pytest.mark.parametrize(
    ("arguments", "profile"),
    [
        ((), "rvy0"),
        (("+define+FROST_RVY=1", "-DFROST_RVY_HYBRID=1"), "hybrid"),
        (("-DFROST_RVY_HYBRID=1", "+define+A=2+FROST_RVY=1"), "hybrid"),
    ],
)
def test_rvy_design_profile_reads_both_defines(
    arguments: tuple[str, ...], profile: str
) -> None:
    """FROST_RVY_HYBRID=1 beside FROST_RVY=1 selects the hybrid build."""
    assert test_run_cocotb.rvy_design_profile(arguments) == profile


@pytest.mark.parametrize(
    "arguments",
    [
        ("+define+FROST_RVY_HYBRID=1",),
        ("+define+FROST_RVY=1",),
        ("-DFROST_RVY=1",),
        ("+define+FROST_RVY=0",),
        ("+define+FROST_RVY",),
        ("+define+FROST_RVY=1", "-DFROST_RVY=0"),
        ("+define+FROST_RVY=1", "+define+FROST_RVY_HYBRID=1", "-DFROST_RVY=0"),
        ("+define+FROST_RVY=1", "+define+FROST_RVY_HYBRID=0"),
        ("+define+FROST_RVY=1", "+define+FROST_RVY_HYBRID"),
    ],
)
def test_rvy_design_profile_rejects_what_does_not_build(
    arguments: tuple[str, ...],
) -> None:
    """FROST_RVY_HYBRID without RVY, or not defined as 1, is an error."""
    with pytest.raises(ValueError):
        test_run_cocotb.rvy_design_profile(arguments)


@pytest.mark.parametrize(
    ("external_args", "override", "purecap"),
    [
        ("", None, False),
        ("-DFROST_ENABLE_FD=0", None, False),
        ("+define+FROST_RVY=1 +define+FROST_RVY_HYBRID=1", None, False),
        ("+define+FROST_RVY=1 +define+FROST_RVY_HYBRID=1", "0", False),
        ("", "1", True),
    ],
)
def test_program_is_built_purecap_for_an_rvy_design(
    monkeypatch: pytest.MonkeyPatch,
    external_args: str,
    override: str | None,
    purecap: bool,
) -> None:
    """Ordinary programs use integer startup unless the caller requests purecap."""
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", external_args)
    if override is None:
        monkeypatch.delenv("FROST_PURECAP", raising=False)
    else:
        monkeypatch.setenv("FROST_PURECAP", override)
    runner = test_run_cocotb.CocotbRunner(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="hello_world",
    )
    assert runner._purecap_app_build() is purecap

    calls: list[dict[str, object]] = []

    def compile_app(app_name: str, **kwargs: object) -> bool:
        calls.append({"app_name": app_name, **kwargs})
        return True

    monkeypatch.syspath_prepend(str(test_run_cocotb.SW_APPS_DIR))
    compile_app_module = importlib.import_module("compile_app")
    monkeypatch.setattr(compile_app_module, "compile_app", compile_app)
    assert runner._compile_app()
    assert calls[0]["purecap"] is purecap


def test_no_lane_compiles_out_or_disables_assertions() -> None:
    """No lane builds with --no-assert or starts with +verilator+noassert.

    Verilator 5.054 compiles assertions by default (a lane's model is the same
    with and without --assert), so a lane needs no --assert for its assertions
    to be checked; --no-assert removes them from the model and +verilator+noassert turns them off at run time.
    The frost toplevel's start-up +verilator+noassert comes from tests/Makefile,
    and its bench turns the assertions on after the cold reset.
    """
    disabling = {"--no-assert", "-no-assert", "+verilator+noassert"}
    for name, config in test_run_cocotb.TEST_REGISTRY.items():
        assert not disabling.intersection(config.verilator_extra_args), name


@pytest.mark.parametrize("purecap, default", [("0", 500_000), ("1", 1_000_000)])
@pytest.mark.parametrize("caller", [None, 321_987, 1_100_000])
def test_sstvala_cycle_limit(
    monkeypatch: pytest.MonkeyPatch, purecap: str, default: int, caller: int | None
) -> None:
    """Use the program's UART allowance unless the caller supplied a deadline."""
    from real_program_limits import real_program_cycle_limit

    monkeypatch.setenv("FROST_PURECAP", purecap)
    if caller is None:
        monkeypatch.delenv("COCOTB_MAX_CYCLES", raising=False)
    else:
        monkeypatch.setenv("COCOTB_MAX_CYCLES", str(caller))
    runner = test_run_cocotb.CocotbRunner.for_test("sstvala_test")
    try:
        limit = real_program_cycle_limit(runner.app_name, runner.setup_environment())
        assert limit == (default if caller is None else caller)
        assert os.environ.get("COCOTB_MAX_CYCLES") == (
            None if caller is None else str(caller)
        )
    finally:
        runner.restore_environment()
