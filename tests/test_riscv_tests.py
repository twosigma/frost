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

"""Run self-checking riscv-tests ISA tests and benchmarks on FROST.

Each case needs a passing cocotb report and a terminal <<PASS>> on the
guest UART. A <<FAIL>> on the guest UART fails the case. The ISA runner
checks the UART verdict without a signature comparison. Physical ISA tests use a labeled
exit ECALL with a7=93. In rv64mi/scall the preceding U-mode ECALL must reach
the test's M-mode handler. In rv64si/csr the supervisor checks the user exit
before relaying it. Paged tests pass with a0=1 at the user pass site, and F/D
tests must reach their expected final case. Only the rv64ui/simple boot test
and the rv64si/wfi progress test are unnumbered.
The runner also reconciles the pinned source inventory and checks the
terminal TESTNUM recorded before the UART pass marker. Makefile.bench
stages local drivers for the warmup and result checks.

The X3 DDR p Svnapot adapter checks both UART and a low RAM signature.
Run it in the frost image with the pinned riscv-tests checkout installed.

    ./scripts/frost.py run python3 tests/test_riscv_tests.py --test rv64ssvnapot/napot --mem-config ddr --env p

Run these commands in the frost image from the repository root. Clean
tests/ before each cocotb invocation.

    ./scripts/frost.py run pytest tests/test_riscv_test_exits.py
    ./scripts/frost.py run make -C tests clean
    ./scripts/frost.py run python3 tests/test_riscv_tests.py --suites rv64ui rv64um
    ./scripts/frost.py run python3 tests/test_riscv_tests.py --all
    ./scripts/frost.py run python3 tests/test_riscv_tests.py --test rv64ui/add
    ./scripts/frost.py run python3 tests/test_riscv_tests.py --test rv64si/dirty --mem-config ddr --env p
    ./scripts/frost.py run python3 tests/test_riscv_tests.py --benchmarks median qsort
    ./scripts/frost.py run python3 tests/test_riscv_tests.py --all-benchmarks
    ./scripts/frost.py run pytest tests/test_riscv_benchmark_checks.py
    ./scripts/frost.py run pytest tests/test_riscv_tests.py -v -m slow

The pinned rv64ua/lrsc case uses LR.W and SC.W. Its disabled granule
case provides no reservation-size evidence. The AMOs, rv64mzicbo/zero
and DDR rv64si/icache-alias also remain in their upstream suites. Run
./scripts/frost.py cocotb rva23_cached_memory separately for the FROST
cache-block, fetch and atomic profile tests under coherent DMA.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from contextlib import chdir
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest

from coverage_report import record_run

import suite_guard
from test_run_cocotb import CocotbRunner, check_simulation_report, run_in_process_group

# Directory layout
TESTS_DIR = Path(__file__).parent.resolve()
REPO_ROOT = TESTS_DIR.parent
RISCV_TESTS_APP_DIR = REPO_ROOT / "sw" / "apps" / "riscv_tests"
RISCV_TESTS_DIR = RISCV_TESTS_APP_DIR / "riscv-tests"
ISA_DIR = RISCV_TESTS_DIR / "isa"
BENCH_DIR = RISCV_TESTS_DIR / "benchmarks"

# Shared CI suites: isa/ subdirectory name -> description.
ISA_TEST_SUITES = {
    "rv64ui": "RV64 Base Integer",
    "rv64um": "RV64 M Extension",
    "rv64ua": "RV64 A Extension",
    "rv64uc": "RV64 C Extension",
    "rv64uf": "RV64 F Extension",
    "rv64ud": "RV64 D Extension",
    "rv64uzba": "RV64 Zba Extension",
    "rv64uzbb": "RV64 Zbb Extension",
    "rv64uzbs": "RV64 Zbs Extension",
    "rv64uzbkb": "RV64 Zbkb Extension",
    "rv64uzbkx": "RV64 Zbkx Extension",
    "rv64mi": "RV64 Machine-Mode",
    "rv64si": "RV64 Supervisor-Mode",  # S-mode
    "rv64uzbc": "RV64 Zbc Extension",
    "rv64mzicbo": "RV64 Zicboz (cbo.zero)",
    "rv64uzfh": "RV64 Zfhmin loads and stores (ldst.S only)",
}

# Additional DDR p selection with its own X3 build, outside the shared CI
# suite lists. Never let another upstream file inherit this test's adapter.
NAPOT_SUITE = "rv64ssvnapot"
NAPOT_KEY = "rv64ssvnapot_ddr"


def selected_suites(mem_config: str, env: str) -> dict[str, str]:
    """List the suites supported by --all on this tier."""
    if env == "v":
        return {s: desc for s, desc in ISA_TEST_SUITES.items() if s in V_ENV_SUITES}
    if mem_config == "ddr":
        return {
            **ISA_TEST_SUITES,
            NAPOT_SUITE: "Svnapot 64 KiB and reserved N (X3 DDR p)",
        }
    return ISA_TEST_SUITES


# Memory configurations, passed to the riscv_tests Makefiles as MEM_CONFIG,
# which selects the linker script (plus the ROM boot stub for ddr). bram runs
# code and data from low BRAM (pure ISA path); ddr runs the test from the
# cached DDR region, exercising the L1I fetch path and the D-side cached tier.
# Mirrors tests/test_arch_compliance.py.
MEM_CONFIGS = ("bram", "ddr")
DEFAULT_MEM_CONFIG = "bram"

# Test environments, passed to the riscv_tests Makefile as ENV:
#   p (default): the physical environment (the upstream -p variants): no
#                kernel, and each test runs in the mode its RVTEST_RV64*
#                macro selects (user mode for rv64u*).
#   v:           the virtual environment (the upstream -v variants). The test
#                runs as demand-paged Sv39 user code under a supervisor kernel
#                (env_v/), so fetch and data are translated, page faults are
#                delegated to S, and the kernel's fault handler manages the A/D
#                bits (Svade). DDR-only, since page tables and user frames live
#                in cached DDR; user-level suites only.
# The pinned ISA tree has no RVV suite. For vector length and SHA-512 use
# the vec_arch_test_v256 and vec_arch_test_v128 cocotb keys. The generated
# vector suite uses this app's physical build with its own test macros.
ENVS = ("p", "v")
DEFAULT_ENV = "p"
V_ENV_SUITES = frozenset(
    {
        "rv64ui",
        "rv64um",
        "rv64ua",
        "rv64uc",
        "rv64uf",
        "rv64uzfh",
        "rv64ud",
        "rv64uzba",
        "rv64uzbb",
        "rv64uzbc",
        "rv64uzbs",
        "rv64uzbkb",
        "rv64uzbkx",
    }
)
PARALLEL_UNSAFE_MESSAGE = (
    "parallel execution is disabled: workers share application outputs, memory-image "
    "symlinks, and simulator build/results paths; use --parallel 1"
)

# ISA exclusions applied in every tier.
ISA_SKIP_TESTS: dict[str, set[str]] = {
    "rv64mi": {
        "breakpoint",  # Requires debug trigger module
        "pmpaddr",  # PMP not implemented on FROST
    },
}

# Virtual-environment exclusions. Values must be sets, including empty ones.
ISA_SKIP_TESTS_V: dict[str, set[str]] = {}

# These tests require cached DDR; low BRAM has separate instruction and data
# memories and cannot exercise the same behavior.
ISA_SKIP_TESTS_BRAM: dict[str, set[str]] = {
    "rv64ui": {
        # fence.i SMC: a store reaches only the data BRAM, while fence.i's
        # invalidate applies to the cached DDR L1I, so the test is meaningful
        # only in ddr.
        "fence_i",
        # Misaligned loads and stores are performed in hardware only in cached
        # DDR; low BRAM raises the address-misaligned exception.
        "ma_data",
    },
    "rv64si": {
        # The walker's line port reaches only cached DDR. Low-BRAM page
        # tables are rejected; the ddr tier places the whole image in DDR.
        "icache-alias",
        # dirty.S maps physical DRAM_BASE (0x80000000) through a superpage.
        "dirty",
    },
}

# Wall-clock limits for one simulation, including the model build. A limit is
# 1.8 times the slowest time seen in CI, so a slow runner still finishes. The
# job limits in ci.yml sit above these by the setup time.
SIMULATION_TIMEOUT_SECONDS = 7200
DEFAULT_BENCHMARK_TIMEOUT_SECONDS = 3600
BENCHMARK_TIMEOUT_SECONDS = {"mm": 13200}

# Directory -> (description, upstream sources with driver first, double FP).
# Only Towers uses its upstream driver directly.
BENCHMARKS = {
    "median": (
        "Median filter with poisoned output",
        ["median_main.c", "median.c"],
        False,
    ),
    "multiply": (
        "Software multiply with retirement check",
        ["multiply_main.c", "multiply.c"],
        False,
    ),
    "qsort": ("Quicksort against read-only data", ["qsort_main.c"], False),
    "rsort": ("Radix sort against read-only data", ["rsort.c"], False),
    "towers": ("Towers of Hanoi", ["towers_main.c"], False),
    "vvadd": ("Vector-vector add with poisoned output", ["vvadd_main.c"], False),
    "dhrystone": ("Dhrystone final state", ["dhrystone_main.c", "dhrystone.c"], False),
    "mm": ("Matrix multiply with precomputed bounds", ["mm_main.c", "mm.c"], True),
    "spmv": (
        "Sparse matrix-vector multiply with poisoned output",
        ["spmv_main.c"],
        True,
    ),
}


@dataclass
class TestResult:
    """Result of a single test."""

    __test__ = False

    test_name: str
    suite: str
    status: str  # "PASS", "FAIL", "SKIP"
    message: str = ""
    body: str = ""


def discover_isa_tests(
    suite: str, mem_config: str = DEFAULT_MEM_CONFIG, env: str = DEFAULT_ENV
) -> list[Path]:
    """Find all .S test files for an ISA test suite (tier/env-aware skips)."""
    suite_dir = ISA_DIR / suite
    if not suite_dir.is_dir():
        return []
    if env == "v" and suite not in V_ENV_SUITES:
        return []

    if suite == NAPOT_SUITE:
        source = suite_dir / "napot.S"
        return (
            [source] if (mem_config, env) == ("ddr", "p") and source.is_file() else []
        )

    # move.S requires FSGNJ.H and fcvt.S includes integer conversions.
    # Only ldst.S uses just FLH and FSH from the scalar half subset.
    tests = sorted(suite_dir.glob("ldst.S" if suite == "rv64uzfh" else "*.S"))

    skip_set = set(ISA_SKIP_TESTS.get(suite, set()))
    if mem_config == "bram":
        skip_set |= ISA_SKIP_TESTS_BRAM.get(suite, set())
    if env == "v":
        skip_set |= ISA_SKIP_TESTS_V.get(suite, set())
    if skip_set:
        tests = [t for t in tests if t.stem not in skip_set]

    return tests


def compile_isa_test(
    test_src: Path, mem_config: str = DEFAULT_MEM_CONFIG, env: str = DEFAULT_ENV
) -> bool:
    """Compile a single ISA test, returns True on success."""
    build_env = dict(os.environ)
    subprocess.run(
        ["make", "clean"],
        check=True,
        cwd=RISCV_TESTS_APP_DIR,
        capture_output=True,
        text=True,
        timeout=30,
        env=build_env,
    )

    rel_src = test_src.relative_to(RISCV_TESTS_APP_DIR)
    result = subprocess.run(
        [
            "make",
            f"TEST_SRC={rel_src}",
            f"MEM_CONFIG={mem_config}",
            f"ENV={env}",
            "TEST_CFLAGS=-DFROST_ISA_WITNESS",
        ],
        cwd=RISCV_TESTS_APP_DIR,
        capture_output=True,
        text=True,
        timeout=120,
        env=build_env,
    )
    if result.returncode != 0:
        return False
    return True


def compile_benchmark(bench_name: str, mem_config: str = DEFAULT_MEM_CONFIG) -> bool:
    """Compile a single benchmark, returns True on success."""
    subprocess.run(
        ["make", "clean"],
        check=True,
        cwd=RISCV_TESTS_APP_DIR,
        capture_output=True,
        text=True,
        timeout=30,
    )

    result = subprocess.run(
        [
            "make",
            "-f",
            "Makefile.bench",
            f"BENCH={bench_name}",
            f"MEM_CONFIG={mem_config}",
        ],
        cwd=RISCV_TESTS_APP_DIR,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        return False
    return True


@dataclass
class GuestRun:
    """Keep simulator diagnostics separate from the completed guest's UART."""

    returncode: int
    stdout: str
    stderr: str
    uart: str = ""
    report_error: str = ""


def _read_uart(path: Path, app: str) -> str:
    """Require exactly one completed boot of the requested application."""
    record = json.loads(path.read_text())
    if not isinstance(record, dict) or record.get("app") != app:
        raise ValueError(f"Expected a guest record for {app}")
    runs = record.get("runs")
    if not isinstance(runs, list) or len(runs) != 1 or not isinstance(runs[0], str):
        raise ValueError(f"Expected one UART capture for {app}")
    return runs[0]


def _guest_result(
    process: subprocess.CompletedProcess[str], report: Path, capture: Path, app: str
) -> GuestRun:
    """Read both artifacts produced by this simulator invocation."""
    result = GuestRun(process.returncode, process.stdout, process.stderr)
    if process.returncode == 0:
        try:
            check_simulation_report(report, ("test_real_program",))
            result.uart = _read_uart(capture, app)
        except (OSError, RuntimeError, ValueError) as error:
            result.report_error = f"Invalid simulation result: {error}"
    return result


def run_simulation(
    simulator: str,
    max_cycles: str = "10000000",
    coverage_label: str = "riscv_tests",
    timeout: int = SIMULATION_TIMEOUT_SECONDS,
    *,
    app_dir: Path | None = None,
) -> GuestRun | None:
    """Run one ISA, benchmark or torture image and collect its own verdict.

    coverage_label names the run's coverage file under FROST_COVERAGE=1.
    timeout is the wall-clock limit in seconds, covering the model build too.
    """
    if app_dir is None:
        app_dir = RISCV_TESTS_APP_DIR
    runner = CocotbRunner(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name=None,
    )
    runner.coverage_label = coverage_label

    os.environ["SIM"] = simulator
    env = runner.setup_environment()
    env.setdefault("FROST_NIC_MAC_CLOCKS", "0")
    sim_build_dir = runner._get_sim_build_dir(env)
    env["SIM_BUILD"] = str(sim_build_dir)
    env["COCOTB_MAX_CYCLES"] = max_cycles
    # These programs mutate memory that persists across resets in DDR.
    env["COCOTB_NUM_RUNS"] = "1"

    original_dir = os.getcwd()
    os.chdir(TESTS_DIR)

    try:
        needs_clean = simulator != "verilator" or runner._verilator_needs_rebuild(
            sim_build_dir
        )
        if needs_clean:
            subprocess.run(["make", "clean"], check=True)

        for mem_name in ("sw.mem", "sw64.mem", "sw_ddr.mem"):
            mem_path = Path(mem_name)
            mem_path.unlink(missing_ok=True)
            mem_path.symlink_to(app_dir / mem_name)

        pythonpath = env.get("PYTHONPATH", "")
        cmd = (
            f"export PYTHONPATH='{pythonpath}' && "
            f"make COCOTB_TEST_MODULES='cocotb_tests.test_real_program' "
            f"TOPLEVEL=frost"
        )
        report = Path(env.get("COCOTB_RESULTS_FILE", "results.xml"))
        report.unlink(missing_ok=True)
        with TemporaryDirectory() as directory:
            capture = Path(directory) / "guest.json"
            env["FROST_GUEST_RESULT_FILE"] = str(capture)
            record_run(env)
            process = run_in_process_group(
                ["bash", "-c", cmd], env=env, timeout=timeout
            )
            result = _guest_result(process, report, capture, app_dir.name)
            if (
                process.returncode == 0
                and not result.report_error
                and simulator == "verilator"
            ):
                runner._update_verilator_toplevel_marker(sim_build_dir)
            return result

    except subprocess.TimeoutExpired as error:
        for output in (error.stdout, error.stderr):
            print(
                output.decode(errors="replace")
                if isinstance(output, bytes)
                else output or "",
                flush=True,
            )
        return None
    finally:
        for mem_name in ("sw.mem", "sw64.mem", "sw_ddr.mem"):
            mem_path = Path(mem_name)
            if mem_path.exists() or mem_path.is_symlink():
                mem_path.unlink()
        os.chdir(original_dir)


_TESTNUM_EXIT = re.compile(r"#([0-9a-f]{8,16}) <<PASS>>")


def check_pass_fail(
    sim_result: GuestRun | subprocess.CompletedProcess[str], *, numbered: bool = False
) -> tuple[str, str]:
    """Require a clean simulator exit, fresh passing XML and one final UART verdict."""
    if sim_result.returncode != 0:
        log = (sim_result.stdout or "") + (sim_result.stderr or "")
        print(log, flush=True)
        for line in log.splitlines():
            if "<<FAIL>>" in line:
                return "FAIL", f"Test reported failure: {line.strip()}"
        return "FAIL", f"Simulation error (exit code {sim_result.returncode})"

    if not isinstance(sim_result, GuestRun):
        return "FAIL", "No guest UART record"
    if sim_result.report_error:
        return "FAIL", sim_result.report_error
    uart = sim_result.uart
    if "<<FAIL>>" in uart:
        return "FAIL", "Guest printed <<FAIL>>"
    terminal = uart.rstrip("\r\n").rpartition("\n")[2]
    valid = (
        _TESTNUM_EXIT.fullmatch(terminal) is not None
        if numbered
        else terminal == "<<PASS>>"
    )
    if uart.count("<<PASS>>") != 1 or not valid:
        verdict = "a numbered <<PASS>>" if numbered else "one terminal <<PASS>>"
        return "FAIL", f"Expected {verdict} line on the guest UART"
    return "PASS", ""


def run_single_isa_test(
    test_src: Path,
    suite: str,
    simulator: str,
    mem_config: str = DEFAULT_MEM_CONFIG,
    env: str = DEFAULT_ENV,
) -> TestResult:
    """Build, simulate, and verify a single ISA test."""
    test_name = test_src.stem

    if suite == NAPOT_SUITE:
        if test_src not in discover_isa_tests(suite, mem_config, env):
            return TestResult(
                test_name, suite, "FAIL", "Only napot.S in DDR p is supported"
            )
        # Use the same registry build and checked cocotb entry as a direct
        # invocation. The shared ISA model lacks the X3 parameters.
        try:
            with TemporaryDirectory() as directory, chdir(REPO_ROOT):
                capture = Path(directory) / "guest.json"
                report = Path(directory) / "results.xml"
                process = run_in_process_group(
                    [
                        "bash",
                        "-c",
                        f"cd tests && make clean && ./test_run_cocotb.py {NAPOT_KEY}",
                    ],
                    env={
                        **os.environ,
                        "FROST_GUEST_RESULT_FILE": str(capture),
                        "COCOTB_RESULTS_FILE": str(report),
                    },
                    timeout=SIMULATION_TIMEOUT_SECONDS,
                )
                napot_result = _guest_result(process, report, capture, "riscv_tests")
        except subprocess.TimeoutExpired:
            return TestResult(test_name, suite, "FAIL", "Simulation timed out")
        status, message = check_pass_fail(napot_result)
        if status == "PASS" and not all(
            f"Svnapot {body} verified" in napot_result.stdout
            for body in ("store", "reserved")
        ):
            return TestResult(
                test_name, suite, "FAIL", "Missing Svnapot signature evidence"
            )
        return TestResult(test_name, suite, status, message)

    if suite == "rv64uzfh" and test_name != "ldst":
        return TestResult(
            test_name, suite, "FAIL", "Outside the Zfhmin load/store subset"
        )

    if not compile_isa_test(test_src, mem_config, env):
        # These tests fit both tiers; compilation failure must fail the run.
        return TestResult(test_name, suite, "FAIL", "Compilation failed")

    # The virtual environment demand-pages every user page through the
    # supervisor kernel (fault, copy, retry), so it needs more cycles.
    max_cycles = "20000000" if env == "v" else "10000000"
    if (suite, test_name, mem_config, env) == ("rv64si", "dirty", "ddr", "p"):
        max_cycles = "10000"
    result = run_simulation(
        simulator,
        max_cycles=max_cycles,
        coverage_label=f"riscv_tests_{suite}_{env}_{test_name}",
    )
    if result is None:
        return TestResult(test_name, suite, "FAIL", "Simulation timed out")

    status, message = check_pass_fail(result, numbered=True)
    if status != "PASS":
        return TestResult(test_name, suite, status, message)
    terminal = result.uart.rstrip("\r\n").rpartition("\n")[2]
    match = _TESTNUM_EXIT.fullmatch(terminal)
    assert match is not None
    number = int(match[1], 16)
    if not suite_guard.valid_testnum(f"{suite}/{test_name}.S", number):
        return TestResult(
            test_name, suite, "FAIL", f"Unexpected final TESTNUM={number}"
        )
    return TestResult(test_name, suite, "PASS", body=f"TESTNUM={number}")


def run_single_benchmark(
    bench_name: str, simulator: str, mem_config: str = DEFAULT_MEM_CONFIG
) -> TestResult:
    """Build, simulate, and verify a single benchmark."""
    if bench_name not in BENCHMARKS:
        return TestResult(
            bench_name, "benchmarks", "SKIP", f"Unknown benchmark: {bench_name}"
        )

    if not compile_benchmark(bench_name, mem_config):
        return TestResult(bench_name, "benchmarks", "FAIL", "Compilation failed")

    # Benchmarks may need more cycles than ISA tests
    result = run_simulation(
        simulator,
        max_cycles="50000000",
        coverage_label=f"riscv_tests_benchmark_{bench_name}",
        timeout=BENCHMARK_TIMEOUT_SECONDS.get(
            bench_name, DEFAULT_BENCHMARK_TIMEOUT_SECONDS
        ),
    )
    if result is None:
        return TestResult(bench_name, "benchmarks", "FAIL", "Simulation timed out")

    status, message = check_pass_fail(result)
    return TestResult(bench_name, "benchmarks", status, message)


def _print_result(result: TestResult) -> None:
    """Print a single test result."""
    status_str = {"PASS": "PASS", "FAIL": "FAIL", "SKIP": "SKIP"}[result.status]
    line = f"  {result.test_name:40s} {status_str} {result.body}"
    if result.message and result.status != "PASS":
        first_line = result.message.split("\n")[0]
        line += f"  ({first_line})"
    print(line)


def run_suite_tests(
    suite: str,
    simulator: str,
    parallel: int = 1,
    mem_config: str = DEFAULT_MEM_CONFIG,
    env: str = DEFAULT_ENV,
) -> list[TestResult]:
    """Run all tests for a given ISA test suite."""
    if parallel != 1:
        raise ValueError(PARALLEL_UNSAFE_MESSAGE)

    tests = discover_isa_tests(suite, mem_config, env)
    if not tests and suite == NAPOT_SUITE:
        return [TestResult("napot", suite, "FAIL", "Missing napot.S or not DDR p")]
    if not tests:
        print(f"  No tests found for suite {suite} (env={env})")
        return []

    desc = selected_suites(mem_config, env).get(suite, suite)
    print(
        f"\nSuite: {suite} - {desc} ({len(tests)} tests, mem-config={mem_config}, env={env})"
    )

    results = []

    for test_src in tests:
        result = run_single_isa_test(test_src, suite, simulator, mem_config, env)
        results.append(result)
        _print_result(result)

    return results


def run_benchmark_tests(
    bench_names: list[str],
    simulator: str,
    mem_config: str = DEFAULT_MEM_CONFIG,
) -> list[TestResult]:
    """Run specified benchmarks."""
    print(f"\nBenchmarks ({len(bench_names)} tests, mem-config={mem_config})")

    results = []
    for bench_name in bench_names:
        result = run_single_benchmark(bench_name, simulator, mem_config)
        results.append(result)
        _print_result(result)

    return results


# =============================================================================
# Pytest Integration
# =============================================================================


def test_napot_ddr_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Select only the pinned DDR p case, even without a submodule checkout."""
    import json

    from test_run_cocotb import TEST_REGISTRY

    selection = json.loads(
        (REPO_ROOT / "verif/targets/rva23_non_h_tests.json").read_text()
    )
    case = next(
        item
        for item in selection["vm_signature_tests"]["programs"]
        if item["test"] == NAPOT_KEY
    )
    gitlink = subprocess.check_output(
        ["git", "ls-files", "--stage", "sw/apps/riscv_tests/riscv-tests"],
        cwd=REPO_ROOT,
        text=True,
    ).split()
    assert gitlink[:2] == ["160000", case["gitlink"]]
    env = dict(TEST_REGISTRY[NAPOT_KEY].extra_env)
    assert env["ENV"] == case["env"] == "p"
    upstream = ISA_DIR / NAPOT_SUITE / "napot.S"
    assert (
        upstream
        == REPO_ROOT / case["upstream"]
        == RISCV_TESTS_APP_DIR / env["TEST_SRC"]
    )
    assert f'#include "{env["TEST_SRC"]}"' in (REPO_ROOT / case["source"]).read_text()
    if ISA_DIR.is_dir():
        assert discover_isa_tests(NAPOT_SUITE, "ddr", "p") == [upstream]
    monkeypatch.setattr(sys.modules[__name__], "ISA_DIR", tmp_path)
    folder = tmp_path / NAPOT_SUITE
    folder.mkdir()
    (folder / "unrelated.S").touch()
    assert (
        run_suite_tests(NAPOT_SUITE, "verilator", mem_config="ddr")[0].status == "FAIL"
    )
    source = folder / "napot.S"
    source.touch()
    for tier, mode in (("bram", "p"), ("ddr", "v")):
        assert NAPOT_SUITE not in selected_suites(tier, mode)
        assert not discover_isa_tests(NAPOT_SUITE, tier, mode)
        assert (
            run_single_isa_test(source, NAPOT_SUITE, "verilator", tier, mode).status
            == "FAIL"
        )
    assert NAPOT_SUITE in selected_suites("ddr", "p")
    assert discover_isa_tests(NAPOT_SUITE, "ddr", "p") == [source]

    output = "<<PASS>>"

    def simulate(
        command: list[str], *, env: dict[str, str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        assert command[-1].endswith(f"./test_run_cocotb.py {NAPOT_KEY}")
        capture = Path(env["FROST_GUEST_RESULT_FILE"])
        report = Path(env["COCOTB_RESULTS_FILE"])
        assert not capture.exists() and not report.exists()
        capture.write_text(json.dumps({"app": "riscv_tests", "runs": ["<<PASS>>\n"]}))
        report.write_text('<testsuite><testcase name="test_real_program"/></testsuite>')
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(sys.modules[__name__], "run_in_process_group", simulate)
    for evidence, want in (("", "FAIL"), ("store", "FAIL"), ("reserved", "PASS")):
        if evidence:
            output += f"\nSvnapot {evidence} verified"
        results = run_suite_tests(NAPOT_SUITE, "verilator", mem_config="ddr")
        assert [(result.test_name, result.status) for result in results] == [
            ("napot", want)
        ]

    # Isolate the additional suite. With no shared cases, --all can only
    # succeed if it actually ran the adapted test and checked both records.
    monkeypatch.setattr(sys.modules[__name__], "ISA_TEST_SUITES", {})
    monkeypatch.setattr(suite_guard, "missing_checkout", lambda *paths: None)
    monkeypatch.setattr(sys, "argv", [__file__, "--all", "--mem-config", "ddr"])
    assert main() == 0
    valid_output = output
    output = "<<PASS>>"
    assert main() == 1

    # The local case runs alongside a pinned CI suite without entering its
    # outcome inventory or masking the adapter's independent verdict.
    original_runner = run_suite_tests

    def run_mixed(suite: str, *args: Any, **kwargs: Any) -> list[TestResult]:
        if suite == "rv64uzfh":
            return [TestResult("ldst", suite, "PASS", body="TESTNUM=3")]
        return original_runner(suite, *args, **kwargs)

    monkeypatch.setattr(
        sys.modules[__name__], "ISA_TEST_SUITES", {"rv64uzfh": "Zfhmin"}
    )
    monkeypatch.setattr(sys.modules[__name__], "run_suite_tests", run_mixed)
    monkeypatch.setattr(suite_guard, "check_pin", lambda *_: case["gitlink"])
    outcomes = tmp_path / "outcomes.jsonl"
    monkeypatch.setattr(
        sys,
        "argv",
        [__file__, "--all", "--mem-config", "ddr", "--outcomes", str(outcomes)],
    )
    output = valid_output
    assert main() == 0
    records = [json.loads(line) for line in outcomes.read_text().splitlines()]
    assert [r["source"] for r in records] == ["rv64uzfh/ldst.S"]
    output = "<<PASS>>"
    assert main() == 1


def test_counter_trap_companion_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The local DDR companion has its own endpoint outside the mi/si suites."""
    import importlib
    import json

    verif = REPO_ROOT / "verif"
    monkeypatch.syspath_prepend(str(verif))
    target = json.loads((verif / "targets/rva23_non_h.json").read_text())
    selection = json.loads((verif / "targets/rva23_non_h_tests.json").read_text())
    case = selection["counter_trap_companion"]
    assert case["test"] == "rva23_priv_test"
    assert case["test"] not in ISA_TEST_SUITES
    for source in [*case["sources"], case["checker"]]:
        assert (REPO_ROOT / source).is_file()
    for key, value in case["environment"].items():
        monkeypatch.setenv(key, value)
    runner = CocotbRunner.for_test(case["test"])
    try:
        assert runner.app_name == case["test"]
        assert runner.hdl_toplevel_module == "frost"
        assert runner.mem_config == "ddr"
        env = runner.setup_environment()
        args = env["FROST_VERILATOR_EXTRA_ARGS"].split()
        for name, value in target["build"]["parameters"].items():
            assert f"-G{name}={value}" in args
        for name, value in target["build"]["defines"].items():
            assert f"-D{name}={value}" in args
        assert "-DFROST_WIDE_DDR_TEST" in args
        assert int(env["DDR_MODEL_BYTES"]) == target["memory"]["cached_ddr"]["size"]
        assert env["COCOTB_NUM_RUNS"] == "1"
        bench = importlib.import_module(runner.python_test_module)
        monkeypatch.chdir(tmp_path)
        (tmp_path / "sw.mem").symlink_to(
            REPO_ROOT / "sw/apps" / case["test"] / "sw.mem"
        )
        assert bench.get_expected_behavior() == (
            "<<SIGNATURE>>",
            None,
            True,
            case["test"],
        )
        monkeypatch.delenv("FROST_RVA23_COUNTER_TRAPS")
        assert bench.get_expected_behavior() == ("<<PASS>>", None, True, case["test"])
    finally:
        runner.restore_environment()


@pytest.mark.parametrize(
    ("mem_config", "env", "expected"),
    (
        ("bram", "p", set(ISA_TEST_SUITES)),
        ("ddr", "p", set(ISA_TEST_SUITES)),
        ("ddr", "v", set(V_ENV_SUITES)),
    ),
    ids=["bram-p", "ddr-p", "ddr-v"],
)
def test_riscv_tests_ci_coverage(mem_config: str, env: str, expected: set[str]) -> None:
    """Every shared ISA suite reaches CI in each applicable tier and env."""
    import yaml  # type: ignore[import-untyped]

    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/ci.yml").read_text())
    jobs = workflow["jobs"]["test-riscv-tests"]["strategy"]["matrix"]["include"]
    selected = [
        suite
        for job in jobs
        if job["mem_config"] == mem_config and job["env"] == env
        for suite in job["suites"].split()
    ]
    assert len(selected) == len(set(selected))
    assert set(selected) == expected
    if ISA_DIR.is_dir():
        inventories = [discover_isa_tests(suite, mem_config, env) for suite in selected]
        assert all(inventories)
        suite_guard.check_pin(suite_guard.ISA, RISCV_TESTS_DIR)
        if (mem_config, env) == ("ddr", "p"):
            assert {
                s.relative_to(ISA_DIR).as_posix() for s in ISA_DIR.glob("rv64*/*.S")
            } == {c.source for c in suite_guard.inventory(suite_guard.ISA)}
            assert discover_isa_tests("rv64uzfh", mem_config, env) == [
                ISA_DIR / "rv64uzfh/ldst.S"
            ]
            assert set(suite_guard.last_testnums()) == {
                p.relative_to(ISA_DIR).as_posix()
                for suite in ("rv64uf", "rv64ud", "rv64uzfh")
                for p in discover_isa_tests(suite, mem_config, env)
            }
        required = suite_guard.planned(suite_guard.ISA, mem_config, env, selected)
        assert Counter(
            src.relative_to(ISA_DIR).as_posix()
            for files in inventories
            for src in files
        ) == Counter(c.source for c in required)
        assert (
            sum(map(len, inventories))
            == {("bram", "p"): 179, ("ddr", "p"): 183, ("ddr", "v"): 160}[
                mem_config, env
            ]
        )


@pytest.mark.cocotb
@pytest.mark.slow
class TestRiscvTests:
    """riscv-tests ISA tests."""

    SUITES = list(ISA_TEST_SUITES.keys())

    @pytest.mark.parametrize("suite", SUITES)
    def test_riscv_isa_suite(self, suite: str, capsys: Any) -> None:
        """Run riscv-tests ISA suite for a given test category.

        Parametrized by suite (not individual test) for manageable pytest output.
        """
        os.environ["SIM"] = "verilator"
        with capsys.disabled():
            print(f"\nRunning riscv-tests ISA suite {suite}...")
            results = run_suite_tests(suite, "verilator")

        failed = [r for r in results if r.status == "FAIL"]
        if failed:
            msg = "\n".join(f"  {r.test_name}: {r.message}" for r in failed)
            pytest.fail(f"{len(failed)} riscv-test(s) failed:\n{msg}")


@pytest.mark.cocotb
@pytest.mark.slow
class TestRiscvBenchmarks:
    """riscv-tests benchmarks."""

    BENCH_NAMES = list(BENCHMARKS.keys())

    @pytest.mark.parametrize("bench_name", BENCH_NAMES)
    def test_riscv_benchmark(self, bench_name: str, capsys: Any) -> None:
        """Run a single riscv-tests benchmark."""
        os.environ["SIM"] = "verilator"
        with capsys.disabled():
            print(f"\nRunning riscv-tests benchmark {bench_name}...")
            result = run_single_benchmark(bench_name, "verilator")
            _print_result(result)

        if result.status == "FAIL":
            pytest.fail(f"Benchmark {bench_name} failed: {result.message}")


# =============================================================================
# Standalone CLI
# =============================================================================


def main() -> int:
    """Run riscv-tests on FROST."""
    parser = argparse.ArgumentParser(
        description="Run riscv-tests ISA tests and benchmarks on FROST",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Examples:
  %(prog)s --suites rv64ui rv64um
  %(prog)s --all
  %(prog)s --test rv64ui/add
  %(prog)s --benchmarks median qsort mm
  %(prog)s --all-benchmarks
  %(prog)s --list

Shared ISA test suites: {", ".join(ISA_TEST_SUITES.keys())}
Additional X3 DDR p suite: {NAPOT_SUITE}
Available benchmarks: {", ".join(BENCHMARKS.keys())}
""",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--suites",
        nargs="+",
        metavar="SUITE",
        help="ISA test suites to run (e.g., rv64ui rv64um)",
    )
    group.add_argument(
        "--all",
        action="store_true",
        help="Run all supported ISA test suites",
    )
    group.add_argument(
        "--test",
        metavar="SUITE/TEST",
        help="Run a single test (e.g., rv64ui/add)",
    )
    group.add_argument(
        "--benchmarks",
        nargs="+",
        metavar="BENCH",
        help="Benchmarks to run (e.g., median qsort mm)",
    )
    group.add_argument(
        "--all-benchmarks",
        action="store_true",
        help="Run all supported benchmarks",
    )
    group.add_argument(
        "--list",
        action="store_true",
        help="List available test suites and benchmarks",
    )
    parser.add_argument(
        "--parallel",
        type=int,
        default=1,
        metavar="N",
        help="Number of workers; only 1 is supported",
    )
    parser.add_argument(
        "--mem-config",
        choices=MEM_CONFIGS,
        default=DEFAULT_MEM_CONFIG,
        help=(
            f"Memory configuration: {', '.join(MEM_CONFIGS)} "
            f"(default: {DEFAULT_MEM_CONFIG}). bram = low-BRAM ISA path; "
            "ddr = run from the cached DDR region."
        ),
    )
    parser.add_argument(
        "--env",
        choices=ENVS,
        default=DEFAULT_ENV,
        help=(
            f"Test environment: {', '.join(ENVS)} (default: {DEFAULT_ENV}). "
            "p = physical, no kernel (the -p variants); v = demand-paged Sv39 user "
            "code under the env_v supervisor kernel (the -v variants; "
            "requires --mem-config ddr, user-level suites only)."
        ),
    )

    parser.add_argument(
        "--outcomes",
        type=Path,
        help="Write JSONL for the shared suites and require exactly their pinned CI assignment",
    )
    args = parser.parse_args()
    if args.outcomes and not (args.suites or args.all):
        parser.error("--outcomes requires an ISA suite selection")
    if args.parallel != 1:
        parser.error(PARALLEL_UNSAFE_MESSAGE)
    if args.env == "v" and args.mem_config != "ddr":
        parser.error("--env v requires --mem-config ddr")

    available = selected_suites(args.mem_config, args.env)
    if args.list:
        print("ISA Test Suites:")
        for suite, desc in available.items():
            tests = discover_isa_tests(suite, args.mem_config, args.env)
            print(f"  {suite:20s} {desc:30s} ({len(tests)} tests)")
        print("\nBenchmarks:")
        for name, (desc, _, fp) in BENCHMARKS.items():
            fp_str = " [FP]" if fp else ""
            print(f"  {name:20s} {desc}{fp_str}")
        return 0

    error = suite_guard.missing_checkout(
        "riscv-tests", ISA_DIR, BENCH_DIR, RISCV_TESTS_DIR / "env" / "encoding.h"
    )
    if error:
        print(error)
        return 1

    # Single test mode
    if args.test:
        parts = args.test.split("/")
        if len(parts) != 2:
            print("Error: Test must be in format SUITE/TEST (e.g., rv64ui/add)")
            return 1

        suite, test_name = parts
        test_path = ISA_DIR / suite / f"{test_name}.S"
        if suite == "rv64uzfh" and test_name != "ldst":
            print("Only rv64uzfh/ldst implements the Zfhmin subset")
            return 1
        if not test_path.exists():
            print(f"Error: Test file not found: {test_path}")
            return 1

        print(
            f"=== riscv-tests: {args.test} (mem-config={args.mem_config}, env={args.env}) ==="
        )
        result = run_single_isa_test(
            test_path, suite, "verilator", args.mem_config, args.env
        )
        _print_result(result)
        return 0 if result.status == "PASS" else 1

    # Benchmark mode
    if args.benchmarks or args.all_benchmarks:
        bench_names = (
            list(BENCHMARKS.keys()) if args.all_benchmarks else args.benchmarks
        )

        # Validate benchmark names
        for name in bench_names:
            if name not in BENCHMARKS:
                print(f"Error: Unknown benchmark '{name}'")
                print(f"Available: {', '.join(BENCHMARKS.keys())}")
                return 1

        print("=" * 60)
        print("riscv-tests Benchmark Results")
        print("Simulator: verilator")
        print(f"Benchmarks: {', '.join(bench_names)}")
        print("=" * 60)

        all_results = run_benchmark_tests(bench_names, "verilator", args.mem_config)
        n_pass = sum(1 for r in all_results if r.status == "PASS")
        n_fail = sum(1 for r in all_results if r.status == "FAIL")
        n_skip = sum(1 for r in all_results if r.status == "SKIP")

        print()
        print("=" * 60)
        print(f"Summary: {n_pass} PASS, {n_fail} FAIL, {n_skip} SKIP")
        print("=" * 60)
        error = suite_guard.no_tests_ran("riscv-tests benchmark", n_pass, n_fail)
        if error:
            print(error)
            return 1
        if sorted(r.test_name for r in all_results if r.status == "PASS") != sorted(
            bench_names
        ):
            print(f"Error: expected one pass per benchmark in {bench_names}")
            return 1
        return 1 if n_fail > 0 else 0

    # ISA test suite mode
    suites = list(available) if args.all else args.suites
    ci_suites = [suite for suite in suites if suite != NAPOT_SUITE]

    for suite in suites:
        if suite not in ISA_TEST_SUITES and suite != NAPOT_SUITE:
            print(f"Warning: Suite '{suite}' not in known suites, will try anyway")

    print("=" * 60)
    print("riscv-tests ISA Test Results")
    print("Simulator: verilator")
    print(f"Suites: {', '.join(suites)}")
    print("=" * 60)

    all_results = []
    for suite in suites:
        results = run_suite_tests(
            suite,
            "verilator",
            parallel=args.parallel,
            mem_config=args.mem_config,
            env=args.env,
        )
        if not any(r.status != "SKIP" for r in results):
            print(f"Error: no riscv-tests test ran for suite {suite}")
            return 1
        all_results.extend(results)

    # The Svnapot adapter validates its own signature in the X3 DDR runner.
    if ci_suites and (
        args.outcomes or not any(r.status == "FAIL" for r in all_results)
    ):
        pin = suite_guard.check_pin(suite_guard.ISA, RISCV_TESTS_DIR)
        records = [
            suite_guard.Outcome(
                suite_guard.ISA,
                pin,
                r.suite,
                f"{r.suite}/{r.test_name}.S",
                args.env,
                args.mem_config,
                64,
                0,
                "",
                f"self:isa/{r.suite}/{r.test_name}.S",
                r.status,
                r.body,
                r.message,
            )
            for r in all_results
            if r.suite != NAPOT_SUITE
        ]
        if args.outcomes:
            suite_guard.write_outcomes(args.outcomes, records)
        try:
            suite_guard.reconcile(
                suite_guard.planned(
                    suite_guard.ISA, args.mem_config, args.env, ci_suites
                ),
                records,
            )
        except ValueError as mismatch:
            print(mismatch)
            return 1
    elif args.outcomes:
        suite_guard.write_outcomes(args.outcomes, ())

    # Summary
    n_pass = sum(1 for r in all_results if r.status == "PASS")
    n_fail = sum(1 for r in all_results if r.status == "FAIL")
    n_skip = sum(1 for r in all_results if r.status == "SKIP")

    print()
    print("=" * 60)
    print(f"Summary: {n_pass} PASS, {n_fail} FAIL, {n_skip} SKIP")
    print("=" * 60)

    failed = [r for r in all_results if r.status == "FAIL"]
    if failed:
        print("\nFailed tests:")
        for r in failed:
            print(f"  [{r.suite}] {r.test_name}")
            if r.message:
                for line in r.message.split("\n"):
                    print(f"    {line}")

    error = suite_guard.no_tests_ran("riscv-tests", n_pass, n_fail)
    if error:
        print(error)
        return 1
    return 1 if n_fail > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
