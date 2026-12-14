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

"""Exercise CI result checks with incomplete and contradictory evidence."""

from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any

import pytest

import ci_required
from net10g import run as ethernet
import test_arch_compliance as arch
import test_riscv_tests as isa
import test_riscv_torture as torture
from test_run_cocotb import TEST_REGISTRY, check_simulation_report
import test_yosys_equivalence as equivalence


@pytest.mark.parametrize("group", ["controls", "bridge"])
@pytest.mark.parametrize(
    "problem",
    ["missing", "duplicate", "skipped", "xfail", "xpass", "setup", "teardown", "empty"],
)
def test_required_passes(
    monkeypatch: pytest.MonkeyPatch, group: str, problem: str
) -> None:
    """Require one executed pass per requested or collected node."""
    nodes = ci_required.GROUPS.get(group, ["bridge::one", "bridge::two"])
    monkeypatch.setattr(sys, "argv", ["ci_required.py", group])
    monkeypatch.chdir(Path(ci_required.__file__).resolve().parents[1])

    def run(args: list[str], plugins: list[Any]) -> int:
        (plugin,) = plugins
        selected = nodes if outcome != "empty" else []
        if group == "bridge":
            assert args[1:] == ["tools/vscode-frost/test/test_serial_bridge.py"]
        else:
            assert args[1:] == nodes
        plugin.pytest_collection_finish(
            SimpleNamespace(items=[SimpleNamespace(nodeid=node) for node in selected])
        )
        for index, node in enumerate(selected):
            state = outcome if index == 0 else "pass"
            if state == "missing":
                continue
            report = SimpleNamespace(
                nodeid=node,
                when=state if state in ("setup", "teardown") else "call",
                passed=state not in ("skipped", "xfail"),
            )
            if state in ("xfail", "xpass"):
                report.wasxfail = "known failure"
            plugin.pytest_runtest_logreport(report)
            if state == "duplicate":
                plugin.pytest_runtest_logreport(report)
        return 1 if outcome == "failed" else 0

    monkeypatch.setattr(pytest, "main", run)
    outcome = "pass"
    assert ci_required.main() == 0
    outcome = "failed"
    assert ci_required.main() == 1
    outcome = problem
    with pytest.raises(SystemExit, match="Required"):
        ci_required.main()


@pytest.mark.parametrize("missing", ["architecture", "isa", "root"])
def test_required_prerequisites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    """Fail before pytest if either checkout or the working directory is wrong."""
    monkeypatch.setattr(sys, "argv", ["ci_required.py", "dependencies"])
    monkeypatch.setattr(
        arch, "SUITE_ROOT", tmp_path / "arch" if missing == "architecture" else tmp_path
    )
    monkeypatch.setattr(
        isa, "ISA_DIR", tmp_path / "isa" if missing == "isa" else tmp_path
    )
    monkeypatch.chdir(
        tmp_path
        if missing == "root"
        else Path(ci_required.__file__).resolve().parents[1]
    )
    monkeypatch.setattr(
        pytest, "main", lambda *a, **kw: pytest.fail("ran without prerequisites")
    )
    message = "repository root" if missing == "root" else "Missing required suite"
    with pytest.raises(SystemExit, match=message):
        ci_required.main()


@pytest.mark.parametrize(
    "cases",
    [
        "",
        "<testcase><skipped/></testcase>",
        "<testcase/><testcase><failure/></testcase>",
        "<testcase/><testcase><error/></testcase>",
    ],
)
def test_ethernet_result(tmp_path: Path, cases: str) -> None:
    """One executed pass is necessary and cannot mask a failed case."""
    path = tmp_path / "results.xml"
    with pytest.raises(FileNotFoundError):
        ethernet.verify_result("crc", path)
    path.write_text("<testsuite><testcase/><testcase><skipped/></testcase></testsuite>")
    ethernet.verify_result("crc", path)
    path.write_text(f"<testsuite>{cases}</testsuite>")
    with pytest.raises(SystemExit, match="crc"):
        ethernet.verify_result("crc", path)


def test_ethernet_verify_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Check every saved report without building, even if only the last is missing."""
    monkeypatch.setattr(sys, "argv", ["run.py", "all", "--verify-results"])
    monkeypatch.setattr(ethernet, "__file__", str(tmp_path / "run.py"))
    monkeypatch.setattr(
        ethernet, "Path", lambda path: tmp_path if path == "/.dockerenv" else Path(path)
    )
    monkeypatch.setattr(
        ethernet.subprocess, "run", lambda *a, **kw: pytest.fail("rebuilt a bench")
    )
    results = [
        tmp_path / "sim_build" / name / "results.xml" for name in ethernet.TARGETS
    ]
    for result in results:
        result.parent.mkdir(parents=True)
        result.write_text("<testsuite><testcase/></testsuite>")
    ethernet.main()
    results[-1].unlink()
    with pytest.raises(FileNotFoundError):
        ethernet.main()
    monkeypatch.setattr(ethernet, "TARGETS", {})
    with pytest.raises(SystemExit):
        ethernet.main()
    assert "no Ethernet targets" in capsys.readouterr().err


@pytest.mark.parametrize(
    "key",
    [
        "pa_width_test_2g",
        "pa_vm_fetch_test_2g",
        "pa_dma_test_2g",
        "pa_nic_mmio_test_2g",
    ],
)
def test_aperture_program_result(tmp_path: Path, key: str) -> None:
    """Every sweep program requires one fresh, executed test_real_program pass."""
    required = TEST_REGISTRY[key].required_cases
    report = tmp_path / "results.xml"
    with pytest.raises(RuntimeError, match="valid fresh report"):
        check_simulation_report(report, required)

    passed = '<testcase name="test_real_program"/>'
    report.write_text(f"<testsuite>{passed}</testsuite>")
    check_simulation_report(report, required)

    for cases in (
        '<testcase name="another_test"/>',
        '<testcase name="test_real_program"><skipped/></testcase>',
        '<testcase name="test_real_program"><failure/></testcase>',
        '<testcase name="test_real_program"><error/></testcase>',
        passed * 2,
    ):
        report.write_text(f"<testsuite>{cases}</testsuite>")
        with pytest.raises(RuntimeError):
            check_simulation_report(report, required)


@pytest.mark.parametrize(
    ("extension", "listed", "error"),
    [
        ("F", "fadd_b8-01.S", "will not fit in region"),
        ("D", "fdiv.d_b9-01.S", "overflowed by 128 bytes"),
    ],
)
def test_arch_bram_overflow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extension: str,
    listed: str,
    error: str,
) -> None:
    """Only an approved overflow may skip the sole CI memory tier."""
    monkeypatch.setattr(arch, "SUITE_ROOT", tmp_path)
    reference = tmp_path / "reference"
    reference.touch()
    monkeypatch.setattr(arch, "get_reference_path", lambda *_: reference)
    monkeypatch.setattr(arch, "compile_test", lambda *_: (False, error))
    source = tmp_path / "rv32i_m" / extension / "src" / listed
    assert arch.run_single_test(source, extension, "bram").status == "SKIP"
    result = arch.run_single_test(source.with_name("new.S"), extension, "bram")
    assert result.status == "FAIL"
    assert "Unexpected overflow" in result.message


def test_torture_missing_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail a missing golden signature before building any software."""
    monkeypatch.setattr(torture, "TORTURE_REFERENCES_DIR", tmp_path)
    monkeypatch.setattr(
        torture, "compile_test", lambda *_: pytest.fail("compiled without a reference")
    )
    source = tmp_path / "test_001.S"
    source.touch()
    result = torture.run_single_test(source, "verilator")
    assert result.status == "FAIL"
    assert "No reference" in result.message


@pytest.mark.parametrize("damage", ["missing", "empty"])
def test_frontend_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    """Losing any elaboration or proof log invalidates the bundle."""
    monkeypatch.setenv("FROST_YOSYS_EQUIV_DIR", str(tmp_path))
    paths = [tmp_path / route / "elaborate.log" for route in ("native", "slang")]
    paths.extend(tmp_path / case / "prove.log" for case in equivalence.CASES)
    for path in paths:
        path.parent.mkdir()
        path.write_text("complete")
    equivalence.verify_logs()
    for path in paths:
        if damage == "missing":
            path.unlink()
        else:
            path.write_text("")
        with pytest.raises(ValueError, match="Missing comparison log") as failure:
            equivalence.verify_logs()
        assert str(path) in str(failure.value)
        path.write_text("complete")
