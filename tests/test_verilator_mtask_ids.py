#!/usr/bin/env python3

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

"""Unit and build-wiring checks for hw/sim/fix_verilator_mtask_ids.py."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXER_PATH = ROOT / "hw" / "sim" / "fix_verilator_mtask_ids.py"


def _load_fixer() -> Any:
    """Import hw/sim/fix_verilator_mtask_ids.py directly from the checkout."""
    spec = importlib.util.spec_from_file_location("fix_verilator_mtask_ids", FIXER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_shifts_zero_based_mtasks_and_preserves_execgraph_reset(tmp_path: Path) -> None:
    """Shift 0-based *_mtaskK IDs across files without altering runExecGraph reset."""
    fixer = _load_fixer()
    file_a = tmp_path / "Vtop___024root__0.cpp"
    file_b = tmp_path / "Vtop___024root__1.cpp"
    file_a.write_text(
        "void Vtop___024root__nba_mtask0(void* vlVoidSelf) {\n"
        "    Verilated::mtaskId(0);\n"
        "    Verilated::endOfThreadMTask(vlSymsp->__Vm_evalMsgQp);\n"
        "}\n\n"
        "void Vtop___024root__ico_mtask0(void* vlVoidSelf) {\n"
        "    Verilated::mtaskId(0);\n"
        "    Verilated::endOfThreadMTask(vlSymsp->__Vm_evalMsgQp);\n"
        "}\n",
        encoding="utf-8",
    )
    file_b.write_text(
        "void Vtop___024root__nba_mtask1(void* vlVoidSelf) {\n"
        "    Verilated::mtaskId(1);\n"
        "    Verilated::endOfThreadMTask(vlSymsp->__Vm_evalMsgQp);\n"
        "}\n\n"
        "void Vtop___024root__runExecGraph_nba(void* vlVoidSelf) {\n"
        "    vlSymsp->__Vm_schedule_progress_nba.waitDone(0);\n"
        "    Verilated::mtaskId(0);\n"
        "}\n",
        encoding="utf-8",
    )

    assert fixer.fix_verilator_mtask_ids(tmp_path) == (2, 3)

    text_a = file_a.read_text(encoding="utf-8")
    text_b = file_b.read_text(encoding="utf-8")
    assert "Verilated::mtaskId(1);" in text_a
    assert "Verilated::mtaskId(0);" not in text_a
    assert "nba_mtask1(void* vlVoidSelf) {\n    Verilated::mtaskId(2);" in text_b
    assert "runExecGraph_nba(void* vlVoidSelf) {\n" in text_b
    assert "waitDone(0);\n    Verilated::mtaskId(0);" in text_b

    # Running a second time is a strict no-op.
    assert fixer.fix_verilator_mtask_ids(tmp_path) == (0, 0)


def test_noop_for_single_threaded_and_already_one_based_models(tmp_path: Path) -> None:
    """Leave single-threaded models and already 1-based mtasks untouched."""
    fixer = _load_fixer()
    single = tmp_path / "single"
    single.mkdir()
    (single / "Vtop___024root__0.cpp").write_text(
        "void Vtop___024root___eval_nba(Vtop___024root* vlSelf) {\n}\n",
        encoding="utf-8",
    )
    assert fixer.fix_verilator_mtask_ids(single) == (0, 0)

    one_based = tmp_path / "one_based"
    one_based.mkdir()
    src = one_based / "Vtop___024root__0.cpp"
    original = (
        "void Vtop___024root__nba_mtask0(void* vlVoidSelf) {\n"
        "    Verilated::mtaskId(1);\n"
        "}\n\n"
        "void Vtop___024root__nba_mtask1(void* vlVoidSelf) {\n"
        "    Verilated::mtaskId(2);\n"
        "}\n"
    )
    src.write_text(original, encoding="utf-8")
    assert fixer.fix_verilator_mtask_ids(one_based) == (0, 0)
    assert src.read_text(encoding="utf-8") == original

    sparse = tmp_path / "sparse_no_zero"
    sparse.mkdir()
    sparse_src = sparse / "Vtop___024root__0.cpp"
    sparse_original = (
        "void Vtop___024root__nba_mtask4(void* vlVoidSelf) {\n"
        "    Verilated::mtaskId(4);\n"
        "}\n\n"
        "void Vtop___024root__runExecGraph_nba(void* vlVoidSelf) {\n"
        "    vlSymsp->__Vm_schedule_progress_nba.waitDone(0);\n"
        "    Verilated::mtaskId(0);\n"
        "}\n"
    )
    sparse_src.write_text(sparse_original, encoding="utf-8")
    assert fixer.fix_verilator_mtask_ids(sparse) == (0, 0)
    assert sparse_src.read_text(encoding="utf-8") == sparse_original


@pytest.mark.parametrize(
    "content",
    [
        (
            "void Vtop___024root__nba_mtask0(void* vlVoidSelf) {\n"
            "    Verilated::mtaskId(0);\n"
            "}\n"
            "void Vtop___024root__nba_mtask1(void* vlVoidSelf) {\n"
            "    Verilated::mtaskId(2);\n"
            "}\n"
        ),
        (
            "void Vtop___024root__nba_mtask0(void* vlVoidSelf) {\n"
            "    Verilated::mtaskId(5);\n"
            "}\n"
        ),
        ("void Vtop___024root__nba_mtask0(void* vlVoidSelf) {\n}\n"),
        (
            "void Vtop___024root__nba_task0(void* vlVoidSelf) {\n"
            "    Verilated::mtaskId(0);\n"
            "}\n"
        ),
        (
            "void Vtop___024root::nba_mtask0(void* vlVoidSelf) {\n"
            "    Verilated::mtaskId(0);\n"
            "}\n"
        ),
        (
            "void Vtop___024root__runExecGraph_nba(void* vlVoidSelf) {\n"
            "    Verilated::mtaskId(1);\n"
            "}\n"
        ),
        (
            "void Vtop___024root__runExecGraph_nba(void* vlVoidSelf) {\n"
            "    Verilated::mtaskId(0);\n"
            "    vlSymsp->__Vm_schedule_progress_nba.waitDone(0);\n"
            "}\n"
        ),
        (
            "void Vtop___024root___helper(void* vlVoidSelf) {\n"
            "    Verilated::mtaskId(0);\n"
            "}\n"
        ),
        (
            "void Vtop___024root__nba_mtask0(void* vlVoidSelf) {\n"
            "    Verilated::mtaskId(id);\n"
            "}\n"
        ),
    ],
)
def test_rejects_unexpected_mtask_id_patterns(tmp_path: Path, content: str) -> None:
    """Fail loudly if generated mtask calls deviate from expected patterns."""
    fixer = _load_fixer()
    (tmp_path / "Vtop___024root__0.cpp").write_text(content, encoding="utf-8")
    with pytest.raises(ValueError):
        fixer.fix_verilator_mtask_ids(tmp_path)


def test_makefile_wiring_for_cocotb_and_native(tmp_path: Path) -> None:
    """Threaded builds invoke the mtask fixer before C++ compilation; 1-thread skips it."""
    if shutil.which("make") is None:
        pytest.skip("make is required for Makefile dry-run checks")

    # Provide a verilator stub if the host lacks Verilator 5.052+.
    stub_args: list[str] = []
    verilator = shutil.which("verilator")
    needs_stub = verilator is None or (
        subprocess.run(
            [verilator, "-E", "-fico-change-detect", "/dev/null"],
            capture_output=True,
            timeout=15,
        ).returncode
        != 0
    )
    if needs_stub:
        stub_dir = tmp_path / "vlt_stub"
        stub_dir.mkdir()
        stub = stub_dir / "verilator"
        stub.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "$1" == "--version" ]]; then echo "Verilator 5.054"; exit 0; fi\n'
            "exit 0\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        stub_args = [f"VERILATOR_BIN_DIR={stub_dir}"]

    def cocotb_dry_run(build_name: str, *extra: str) -> str:
        build = tmp_path / build_name
        build.mkdir(exist_ok=True)
        # GNU Make still invokes recursive $(MAKE) under -n, so provide an
        # out-of-date stub Vtop.mk so make prints both verilator and Vtop.mk.
        vtop_mk = build / "Vtop.mk"
        vtop_mk.write_text("all:\n\t@true\n", encoding="utf-8")
        os.utime(vtop_mk, (0, 0))
        env = {
            k: v for k, v in os.environ.items() if not k.startswith(("FROST_", "WAVES"))
        }
        env["NUMBER_OF_CPU_CORES"] = "4"
        proc = subprocess.run(
            [
                "make",
                "--no-print-directory",
                "-f",
                str(ROOT / "tests" / "Makefile"),
                f"ROOT={ROOT}",
                "TOPLEVEL=frost",
                f"SIM_BUILD={build}",
                *stub_args,
                *extra,
                f"{build}/Vtop",
                "-n",
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return proc.stdout

    single = cocotb_dry_run("cocotb_t1", "FROST_VERILATOR_THREADS=1")
    assert "fix_verilator_mtask_ids.py" not in single

    # Imported prebuilt models must skip local C++ patching.
    imp_dir = tmp_path / "imported"
    imp_dir.mkdir()
    for name in ("manifest.json", "Vtop", "Vtop__verFiles.dat"):
        (imp_dir / name).write_text("x", encoding="utf-8")
    imported = cocotb_dry_run(
        "cocotb_t4_import",
        "FROST_VERILATOR_THREADS=4",
        f"FROST_SIM_IMPORT={imp_dir}",
    )
    assert "fix_verilator_mtask_ids.py" not in imported

    # Native Makefile: THREADS=1 skips fixer, THREADS=4 runs it after verilator.
    def native_dry_run(threads: int) -> str:
        sim_build = tmp_path / f"native_t{threads}"
        model_dir = sim_build / f"model_t{threads}_a1_s0_host"
        model_dir.mkdir(parents=True, exist_ok=True)
        (model_dir / ".build-config").write_text("stamp\n", encoding="utf-8")
        proc = subprocess.run(
            [
                "make",
                "--no-print-directory",
                "-C",
                str(ROOT / "hw" / "sim" / "native"),
                f"SIM_BUILD={sim_build}",
                f"THREADS={threads}",
                f"{model_dir}/Vtop.mk",
                "-n",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return proc.stdout

    assert "fix_verilator_mtask_ids.py" not in native_dry_run(1)
    native_t4 = native_dry_run(4)
    assert "fix_verilator_mtask_ids.py" in native_t4
    assert native_t4.index("verilator -j") < native_t4.index(
        "fix_verilator_mtask_ids.py"
    )

    available_cpus = (
        len(os.sched_getaffinity(0))
        if hasattr(os, "sched_getaffinity")
        else (os.cpu_count() or 1)
    )
    if available_cpus < 2:
        pytest.skip(
            "host has fewer than 2 CPUs to exercise FROST_VERILATOR_THREADS > 1"
        )
    threaded = cocotb_dry_run("cocotb_t4", "FROST_VERILATOR_THREADS=4")
    assert "--threads" in threaded
    assert "fix_verilator_mtask_ids.py" in threaded
    assert (
        threaded.index("--threads")
        < threaded.index("fix_verilator_mtask_ids.py")
        < threaded.index("-f Vtop.mk")
    )


def test_packaging_and_manifest_tracking() -> None:
    """Demo image and simulator manifests include hw/sim/fix_verilator_mtask_ids.py."""
    import ci_sim_models
    import rvv_simulator

    assert FIXER_PATH.is_file()
    assert "sim/fix_verilator_mtask_ids.py" in rvv_simulator.NATIVE_INPUTS
    dockerfile = (ROOT / "demo" / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (ROOT / "demo" / "Dockerfile.dockerignore").read_text(
        encoding="utf-8"
    )
    assert (
        "COPY hw/sim/fix_verilator_mtask_ids.py /src/hw/sim/fix_verilator_mtask_ids.py"
        in dockerfile
    )
    assert "!hw/sim/fix_verilator_mtask_ids.py" in dockerignore
    assert "fix_verilator_mtask_ids.py" in Path(ci_sim_models.__file__).read_text(
        encoding="utf-8"
    )


@pytest.mark.skipif(
    shutil.which("verilator") is None,
    reason="verilator is in the frost image",
)
def test_minimal_threaded_mtask0_stop_exits_cleanly_after_fix(tmp_path: Path) -> None:
    """A multithreaded assertion in mtask0 exits cleanly with rc=1 after ID shifting."""
    fixer = _load_fixer()
    sv = tmp_path / "top.sv"
    sv.write_text(
        "module top(input logic clk, input logic fail_en, output logic [31:0] q);\n"
        "  logic [31:0] a, b, c, d;\n"
        "  always_ff @(posedge clk) begin\n"
        "    a <= a + 32'd1;\n"
        '    if (fail_en) assert (1\'b0) else $error("mtask0 test failure");\n'
        "  end\n"
        "  always_ff @(posedge clk) b <= b + 32'd3;\n"
        "  always_ff @(posedge clk) c <= c + 32'd5;\n"
        "  always_ff @(posedge clk) d <= d + 32'd7;\n"
        "  assign q = a ^ b ^ c ^ d;\n"
        "endmodule\n",
        encoding="utf-8",
    )
    main_cpp = tmp_path / "main.cpp"
    main_cpp.write_text(
        '#include "Vtop.h"\n'
        '#include "verilated.h"\n'
        "int main(int argc, char** argv) {\n"
        "    Verilated::commandArgs(argc, argv);\n"
        "    auto* top = new Vtop;\n"
        "    top->clk = 0; top->fail_en = 0; top->eval();\n"
        "    top->clk = 1; top->fail_en = 1; top->eval();\n"
        "    delete top;\n"
        "    return 0;\n"
        "}\n",
        encoding="utf-8",
    )
    mdir = tmp_path / "obj"
    subprocess.run(
        [
            "verilator",
            "--cc",
            "--exe",
            "--assert",
            "--threads",
            "2",
            "-Wno-UNOPTTHREADS",
            "-CFLAGS",
            "-DVL_THREADS_SERIAL_COST=0",
            "-Mdir",
            str(mdir),
            str(sv),
            str(main_cpp),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    # Confirm Verilator placed the $error site in a *_mtask0 function (directly or via callee).
    error_funcs: set[str] = set()
    mtask0_bodies: list[str] = []
    for cpp in sorted(mdir.glob("*.cpp")):
        text = cpp.read_text(encoding="utf-8")
        for match in re.finditer(
            r"^(?:[A-Za-z0-9_]+\s+)*void\s+([A-Za-z0-9_]+)\s*\([^)]*\)\s*\{",
            text,
            re.MULTILINE,
        ):
            body_end = text.find("\n}", match.end())
            assert body_end != -1
            body = text[match.end() : body_end]
            name = match.group(1)
            if "mtask0 test failure" in body:
                error_funcs.add(name)
            if name.endswith("_mtask0"):
                mtask0_bodies.append(body)
    assert error_funcs, "expected generated C++ to contain the $error diagnostic"
    assert mtask0_bodies, "expected generated C++ to contain a *_mtask0 function"
    assert any(
        fn.endswith("_mtask0") or any(fn in body for body in mtask0_bodies)
        for fn in error_funcs
    ), f"expected $error site ({error_funcs}) to run inside *_mtask0"

    # Unpatched 0-based mtask0 fails abnormally (self-join abort or hang) instead of rc=1.
    subprocess.run(
        ["make", "-C", str(mdir), "-f", "Vtop.mk", "-j2"],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    try:
        unpatched = subprocess.run(
            [str(mdir / "Vtop")],
            capture_output=True,
            text=True,
            timeout=10,
        )
        unpatched_out = unpatched.stdout + unpatched.stderr
        assert unpatched.returncode != 1, unpatched_out
        assert "Resource deadlock avoided" in unpatched_out, unpatched_out
    except subprocess.TimeoutExpired:
        pass

    files_updated, mtasks_updated = fixer.fix_verilator_mtask_ids(mdir)
    assert files_updated >= 1
    assert mtasks_updated >= 1
    assert fixer.fix_verilator_mtask_ids(mdir) == (0, 0)

    subprocess.run(
        ["make", "-C", str(mdir), "-f", "Vtop.mk", "-j2"],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    run = subprocess.run(
        [str(mdir / "Vtop")],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert run.returncode == 1, run.stdout + run.stderr
    assert "mtask0 test failure" in run.stdout + run.stderr
    assert "Resource deadlock avoided" not in run.stdout + run.stderr
