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

import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from ci_matrix import workflow_jobs
import ci_required
from net10g import run as ethernet
import test_arch_compliance as arch
import test_riscv_tests as isa
import test_riscv_torture as torture
from test_run_cocotb import TEST_REGISTRY, check_simulation_report
import test_yosys_equivalence as equivalence


@pytest.mark.parametrize("group", ["controls", "bridge", "axi-four-state", "negative"])
@pytest.mark.parametrize(
    "problem",
    [
        "missing",
        "duplicate",
        "skipped",
        "setup_skip",
        "teardown_skip",
        "xfail",
        "xpass",
        "setup",
        "teardown",
        "empty",
    ],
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
        assert args[:2] == ["-v", "-rs"]
        if group == "bridge":
            assert args[2:] == ["tools/vscode-frost/test/test_serial_bridge.py"]
        else:
            assert args[2:] == nodes
        plugin.pytest_collection_finish(
            SimpleNamespace(items=[SimpleNamespace(nodeid=node) for node in selected])
        )
        phases = {"setup": "setup", "setup_skip": "setup", "teardown": "teardown"}
        for index, node in enumerate(selected):
            state = outcome if index == 0 else "pass"
            if state == "missing":
                continue
            skipped = state in ("skipped", "setup_skip", "xfail")
            report = SimpleNamespace(
                nodeid=node,
                when=phases.get(state, "call"),
                passed=not skipped,
                skipped=skipped,
            )
            if state in ("xfail", "xpass"):
                report.wasxfail = "known failure"
            plugin.pytest_runtest_logreport(report)
            if state == "duplicate":
                plugin.pytest_runtest_logreport(report)
            if state == "teardown_skip":
                plugin.pytest_runtest_logreport(
                    SimpleNamespace(
                        nodeid=node, when="teardown", passed=False, skipped=True
                    )
                )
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
        "pma_fault_test_2g",
        "vm_test_2g",
        "pa_nic_packet_test_2g",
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
    """Only a listed overflow may skip BRAM. The same error must fail in DDR."""
    monkeypatch.setattr(arch, "SUITE_ROOT", tmp_path)
    reference = tmp_path / "reference"
    reference.touch()
    monkeypatch.setattr(arch, "get_reference_path", lambda *_: reference)
    monkeypatch.setattr(arch, "compile_test", lambda *_: (False, error))
    source = tmp_path / "rv32i_m" / extension / "src" / listed
    assert arch.run_single_test(source, extension, "bram").status == "SKIP"
    assert arch.run_single_test(source, extension, "ddr").status == "FAIL"
    result = arch.run_single_test(source.with_name("new.S"), extension, "bram")
    assert result.status == "FAIL"
    assert "Unexpected overflow" in result.message


@pytest.mark.parametrize("change", ["dropped", "doubled"])
def test_arch_ddr_inventory_rejects_bad_selection(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Check the actual job union and require a diagnostic naming the damaged path."""
    names = arch.FD_DDR_SHARDS["1/3"]
    if change == "dropped":
        altered, reason = names[1:], "missing"
    else:
        altered, reason = (*names, names[0]), "unexpected"
    monkeypatch.setitem(arch.FD_DDR_SHARDS, "1/3", altered)
    with pytest.raises(AssertionError, match="incomplete F/D inventory") as error:
        arch.test_arch_compliance_ci_coverage("ddr", {"F", "D"})
    assert f"{reason} ['{names[0]}']" in str(error.value)


@pytest.mark.parametrize(
    "other",
    [
        ("--mem-config", "bram"),
        ("--mem-config", "icache"),
        ("--shard", "1/3"),
        ("--no-sim-filter",),
    ],
)
def test_arch_ddr_shard_rejects_other_filters(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    other: tuple[str, ...],
) -> None:
    """The explicit DDR selection cannot be retargeted or resharded."""
    monkeypatch.setattr(sys, "argv", ["arch", "--fd-ddr-shard", "1/3", *other])
    monkeypatch.setattr(arch, "run_single_test", lambda *_: pytest.fail("ran a test"))
    with pytest.raises(SystemExit) as error:
        arch.main()
    assert error.value.code == 2
    assert (
        "--fd-ddr-shard requires DDR and takes no other filters"
        in capsys.readouterr().err
    )


@pytest.mark.parametrize("shard", tuple(arch.FD_DDR_SHARDS))
@pytest.mark.parametrize(
    ("outcome", "detail"),
    [
        ("pass", ""),
        ("skip", "SKIP   (exceeds low-BRAM capacity)"),
        ("wrong-name", "unrelated-01"),
        ("corrupt", "Signature mismatch in run 1"),
        ("truncated", "Signature mismatch in run 1"),
        ("missing", "The bench read no signature"),
        ("error", "Simulation error (exit code 2)"),
    ],
)
def test_arch_ddr_shard_requires_every_signature(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    shard: str,
    outcome: str,
    detail: str,
) -> None:
    """Passing siblings cannot mask a skip, wrong result, bad signature or simulator error."""
    names = arch.FD_DDR_SHARDS[shard]
    if not arch.SUITE_ROOT.is_dir():
        monkeypatch.setattr(arch, "SUITE_ROOT", tmp_path)
        for name in names:
            src = tmp_path / name
            src.parent.mkdir(parents=True, exist_ok=True)
            src.write_text(f'RVTEST_ISA("RV64I{src.parts[-3]}")\n')
    monkeypatch.setattr(arch, "SIGNATURE_FILE", tmp_path / "signature")
    monkeypatch.setattr(
        sys, "argv", ["arch", "--mem-config", "ddr", "--fd-ddr-shard", shard]
    )
    first = Path(names[0]).stem
    seen: list[str] = []
    linked_signature: list[str] = []

    def simulate(
        coverage_label: str, vector_half: bool
    ) -> subprocess.CompletedProcess[str]:
        name = seen[-1]
        source = Path(name)
        ext, stem = source.parts[-3], source.stem
        assert coverage_label == f"arch_{ext}_{name.replace('/', '_')}"
        assert not vector_half
        ref = arch.REFERENCES_DIR / source.parent.parent / f"{stem}.reference_output"
        words = ref.read_text().split()
        linked_signature[:] = ["a5a5a5a5"] * len(words)
        if stem == first and outcome == "corrupt":
            words[-1] = f"{int(words[-1], 16) ^ 1:08x}"
        if stem == first and outcome == "truncated":
            words.pop()
        if stem != first or outcome != "missing":
            arch.SIGNATURE_FILE.write_text(" ".join(words) + "\n")
        code = 2 if stem == first and outcome == "error" else 0
        return subprocess.CompletedProcess(["make"], code, "<<PASS>>", "")

    run = arch.run_single_test

    def check(src: Path, ext: str, tier: str) -> arch.TestResult:
        seen.append(src.relative_to(arch.SUITE_ROOT).as_posix())
        assert (ext, tier) == (src.parts[-3], "ddr")
        if src.stem == first and outcome == "skip":
            return arch.TestResult(first, ext, "SKIP", "exceeds low-BRAM capacity")
        if src.stem == first and outcome == "wrong-name":
            return arch.TestResult("unrelated-01", ext, "PASS")
        return run(src, ext, tier)

    monkeypatch.setattr(arch, "run_single_test", check)
    monkeypatch.setattr(arch, "compile_test", lambda *_: (True, ""))
    monkeypatch.setattr(arch, "initial_signature", lambda _elf: linked_signature)
    monkeypatch.setattr(arch, "run_simulation", simulate)
    assert arch.main() == (0 if outcome == "pass" else 1)
    assert seen == list(names)
    output = capsys.readouterr().out
    for name in names[1:]:
        assert f"{name:40s} PASS" in output
    if detail:
        assert detail in output
        assert f"missing ['{names[0]}']" in output


@pytest.mark.parametrize("name", sorted(arch.FD_LONG | arch.FD_BRAM_OVERFLOW))
def test_arch_ddr_checks_last_word(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Compare the full Spike signature and locate a fault in its final word."""
    source = arch.SUITE_ROOT / name
    extension = source.parts[-3]
    reference = (
        arch.REFERENCES_DIR / "rv32i_m" / extension / f"{source.stem}.reference_output"
    )
    words = reference.read_text().split()
    operation, case_set = source.stem.rsplit("_", 1)
    counts = {
        ("F", "b1"): 55_344,
        ("F", "b8"): 6_740,
        ("F", "b11"): 28_068,
        ("D", "b1"): 55_344,
        ("D", "b8"): 5_928,
        ("D", "b9"): 9_284,
        ("D", "b11"): 42_864,
    }
    count = counts[extension, case_set.split("-", 1)[0]]
    if (
        extension == "F"
        and case_set == "b8-01"
        and operation in {"fmadd", "fmsub", "fnmadd", "fnmsub"}
    ):
        count = 6_768
    assert len(words) == count
    monkeypatch.setattr(arch, "initial_signature", lambda _elf: ["a5a5a5a5"] * count)
    signature = tmp_path / "signature"
    monkeypatch.setattr(arch, "SIGNATURE_FILE", signature)
    monkeypatch.setattr(arch, "compile_test", lambda *_: (True, ""))

    def simulate(
        coverage_label: str, vector_half: bool
    ) -> subprocess.CompletedProcess[str]:
        assert coverage_label == f"arch_{extension}_{name.replace('/', '_')}"
        assert not vector_half
        signature.write_text(" ".join(words) + "\n")
        return subprocess.CompletedProcess([coverage_label], 0, "<<PASS>>")

    monkeypatch.setattr(arch, "run_simulation", simulate)
    assert arch.run_single_test(source, extension, "ddr").status == "PASS"
    words[-1] = f"{int(words[-1], 16) ^ 1:08x}"
    result = arch.run_single_test(source, extension, "ddr")
    assert result.status == "FAIL" and "Signature mismatch" in result.message
    assert f"word {count - 1}:" in result.message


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


def _run_script(tmp_path: Path, job: str, step: str, stub: str, **env: str) -> int:
    runner = tmp_path / "scripts/frost.py"
    runner.parent.mkdir()
    runner.write_text("#!/bin/bash -eu\n" + stub)
    runner.chmod(0o755)
    steps = workflow_jobs()[job]["steps"]
    (command,) = (s["run"] for s in steps if s.get("name") == step)
    return subprocess.run(
        ["bash", "-e", "-c", command], cwd=tmp_path, env={**os.environ, **env}
    ).returncode


@pytest.mark.parametrize("fault", ["none", "empty", "missing", "failed"])
def test_extended_receipts(tmp_path: Path, fault: str) -> None:
    """A stale XML or a successful tee must never hide a missing or failed run."""
    out = tmp_path / "tests/results/extended-cocotb"
    out.mkdir(parents=True)
    (out / "first.xml").write_text("stale")
    stub = """
    [[ "$*" == "--image frost-dev:latest cocotb $4" ]]
    echo "$4" >> invocations
    echo "log for $4"
    if [[ $4 != first || $FAULT != missing ]]; then
        echo "<testsuite/>" > "tests/$COCOTB_RESULTS_FILE"
    fi
    [[ $4 != first || $FAULT != failed ]]
    """
    status = _run_script(
        tmp_path,
        "test-cocotb-extended",
        "Run the selected Cocotb cases",
        stub,
        FAULT=fault,
        CASES="" if fault == "empty" else "first second",
    )
    assert (status == 0) == (fault == "none")
    if fault != "empty":
        assert (tmp_path / "invocations").read_text().splitlines() == [
            "first",
            "second",
        ]
        for key in ("first", "second"):
            assert (out / f"{key}.log").read_text().strip() == f"log for {key}"


@pytest.mark.parametrize("names", ["", "first second"])
def test_aperture_command(tmp_path: Path, names: str) -> None:
    """Exercise both shells with the workflow's positional arguments and clean."""
    stub = """
    [[ "$1 $2 $3" == "--image frost-dev:latest run" ]]
    shift 3
    make() { [[ "$*" == "-C tests clean" ]] && touch clean; }
    python3() {
        [[ -f clean && "$*" == "tests/ci_parallel.py cocotb-names --workers 1 --report-json tests/results/pa.json -- first second" ]] && touch ran
    }
    export -f make python3
    exec "$@"
    """
    status = _run_script(
        tmp_path,
        "test-pa-width",
        "Run aperture checks",
        stub,
        PA_TESTS=names,
        PA_WORKERS="1",
    )
    assert (status == 0) == (tmp_path / "ran").exists() == bool(names)
    steps = workflow_jobs()["test-pa-width"]["steps"]
    (upload,) = (s for s in steps if s.get("name") == "Save aperture results")
    assert (
        upload["with"]["name"]
        == "pa-results-${{ matrix.capacity_gib }}-${{ strategy.job-index }}"
    )
    assert upload["with"]["path"] == "tests/results/pa.json"
    assert upload["with"]["if-no-files-found"] == "error"
