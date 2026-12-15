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

"""Run riscv-torture cases and compare UART signatures with Spike.

Each case needs a passing cocotb report, a terminal UART pass and one matching dump.

Run in the frost image from the repository root, cleaning tests/ before
each invocation:

    ./scripts/frost.py run make -C tests clean
    ./scripts/frost.py run python3 tests/test_riscv_torture.py --all
    ./scripts/frost.py run python3 tests/test_riscv_torture.py --test test_001
    ./scripts/frost.py run pytest tests/test_riscv_torture.py -v -m slow
"""

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

import suite_guard
import test_riscv_tests as isa

# Directory layout
TESTS_DIR = Path(__file__).parent.resolve()
REPO_ROOT = TESTS_DIR.parent
TORTURE_APP_DIR = REPO_ROOT / "sw" / "apps" / "riscv_torture"
# The committed corpus and its Spike reference signatures, as written by
# generate_tests.py.
TORTURE_TESTS_DIR = TORTURE_APP_DIR / "tests_rv64"
TORTURE_REFERENCES_DIR = TORTURE_APP_DIR / "references_rv64"
# The torture Makefile includes this header from the riscv-tests submodule.
ENV_HEADER = REPO_ROOT / "sw/apps/riscv_tests/riscv-tests/env/encoding.h"


# Memory configurations, passed to the torture Makefile as MEM_CONFIG, which
# selects the linker script (plus the ROM boot stub for ddr). bram keeps code,
# data, and signature in low BRAM (pure ISA path). ddr runs the test from the
# cached DDR region, exercising the L1I fetch path and the D-side cached tier.
# Mirrors tests/test_arch_compliance.py.
MEM_CONFIGS = ("bram", "ddr")
DEFAULT_MEM_CONFIG = "bram"
PARALLEL_UNSAFE_MESSAGE = (
    "parallel execution is disabled: workers share application outputs, memory-image "
    "symlinks, and simulator build/results paths; use --parallel 1"
)


@dataclass
class TestResult:
    """Result of a single torture test."""

    __test__ = False

    test_name: str
    status: str  # "PASS" or "FAIL"
    message: str = ""


def discover_tests() -> list[Path]:
    """Find all adapted .S test files."""
    tests_dir = TORTURE_TESTS_DIR
    if not tests_dir.is_dir():
        return []
    return sorted(tests_dir.glob("*.S"))


def test_torture_corpus() -> None:
    """Require all 20 checked-in source/reference pairs, including the last."""
    expected = {f"test_{i:03d}" for i in range(1, 21)}
    assert {p.stem for p in discover_tests()} == expected
    assert {
        p.stem for p in TORTURE_REFERENCES_DIR.glob("*.reference_output")
    } == expected


def get_reference_path(test_src: Path) -> Path:
    """Get the golden reference output path for a test source file."""
    references_dir = TORTURE_REFERENCES_DIR
    return references_dir / f"{test_src.stem}.reference_output"


def compile_test(
    test_src: Path, mem_config: str = DEFAULT_MEM_CONFIG, paged: bool = False
) -> bool:
    """Compile a single torture test, returns True on success.

    ``paged`` selects the Sv39 S-mode environment with a nonidentity DDR
    alias probe. It requires the ddr config.
    """
    env = dict(os.environ)
    subprocess.run(
        ["make", "clean"],
        check=True,
        cwd=TORTURE_APP_DIR,
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )

    rel_src = test_src.relative_to(TORTURE_APP_DIR)
    result = subprocess.run(
        [
            "make",
            f"TEST_SRC={rel_src}",
            f"MEM_CONFIG={mem_config}",
            f"PAGED={int(paged)}",
        ],
        cwd=TORTURE_APP_DIR,
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    return result.returncode == 0


def run_simulation(
    simulator: str, coverage_label: str = "riscv_torture"
) -> isa.GuestRun | None:
    """Use the same single-boot runner and evidence checks as riscv-tests."""
    return isa.run_simulation(
        simulator, coverage_label=coverage_label, app_dir=TORTURE_APP_DIR
    )


def load_reference(ref_path: Path) -> list[str]:
    """Load golden reference signature file."""
    lines = []
    for line in ref_path.read_text().splitlines():
        stripped = line.strip()
        if stripped:
            lines.append(stripped.lower())
    return lines


# frost_footer.S emits little-endian 32-bit words. After the 32 GPRs and
# 32 FPRs come the body's FCSR, two directed fflags samples and 1 KiB of data.
_FCSR_WORD = 2 * (32 + 32)
_DATA_WORD = _FCSR_WORD + 3
_TOTAL_WORDS = _DATA_WORD + 1024 // 4
# The generator pins layout-dependent addresses to a known register set:
# x2/sp, x3/gp, the x30 AMO-address temporary, and the x31 memory base (see
# COMPUTE_GPRS in generate_tests.py). Only those registers' words are
# skipped. The rest of the GPR block is compared against Spike.
_RV64_ADDR_REGS = (2, 3, 30, 31)
_RV64_SKIP_WORDS = frozenset(
    w for reg in _RV64_ADDR_REGS for w in (reg * 2, reg * 2 + 1)
)


def compare_signatures(actual: list[str], expected: list[str]) -> tuple[bool, str]:
    """Return (match, diff_message), excluding link-map-dependent register values.

    _RV64_ADDR_REGS names the registers whose addresses differ from Spike's.
    """
    total_words = _TOTAL_WORDS
    if len(actual) != total_words:
        return (
            False,
            f"actual signature has {len(actual)} words, expected {total_words}",
        )
    if len(expected) != total_words:
        return False, f"reference has {len(expected)} words, expected {total_words}"

    diff_lines = []
    indices = [i for i in range(total_words) if i not in _RV64_SKIP_WORDS]
    for i in indices:
        act = actual[i]
        exp = expected[i]
        if act != exp:
            diff_lines.append(f"  word {i}: got {act}, expected {exp}")
            if len(diff_lines) >= 10:
                diff_lines.append("  ... and more")
                break

    if not diff_lines:
        return True, ""
    return False, "\n".join(diff_lines)


def run_single_test(
    test_src: Path,
    simulator: str,
    mem_config: str = DEFAULT_MEM_CONFIG,
    paged: bool = False,
) -> TestResult:
    """Build, simulate, and verify a single torture test."""
    test_name = test_src.stem

    ref_path = get_reference_path(test_src)
    if not ref_path.is_file():
        return TestResult(test_name, "FAIL", f"No reference output: {ref_path}")

    if not compile_test(test_src, mem_config, paged):
        # These tests fit both tiers; compilation failure must fail the run.
        return TestResult(test_name, "FAIL", "Compilation failed")

    result = run_simulation(simulator, coverage_label=f"riscv_torture_{test_name}")
    if result is None:
        return TestResult(test_name, "FAIL", "Simulation timed out")

    combined_output = (result.stdout or "") + (result.stderr or "")
    for line in combined_output.splitlines():
        if "TESTS=" in line and "PASS=" in line and "FAIL=" in line:
            print(line)

    status, message = isa.check_pass_fail(result)
    if status != "PASS":
        return TestResult(test_name, "FAIL", message)

    # The footer emits only the signature and the verdict. Never skip a
    # corrupt word or concatenate partial dumps around simulator messages.
    words = result.uart.rstrip("\r\n").splitlines()[:-1]
    if not all(re.fullmatch(r"[0-9a-fA-F]{8}", word) for word in words):
        return TestResult(test_name, "FAIL", "Malformed UART signature")
    expected = load_reference(ref_path)
    match, diff = compare_signatures([word.lower() for word in words], expected)
    if not match:
        return TestResult(test_name, "FAIL", f"Signature mismatch: {diff}")
    return TestResult(test_name, "PASS")


def _print_result(result: TestResult) -> None:
    """Print a single test result."""
    line = f"  {result.test_name:40s} {result.status}"
    if result.message and result.status != "PASS":
        first_line = result.message.split("\n")[0]
        line += f"  ({first_line})"
    print(line)


def run_all_tests(
    simulator: str,
    parallel: int = 1,
    mem_config: str = DEFAULT_MEM_CONFIG,
    paged: bool = False,
) -> list[TestResult]:
    """Run all torture tests."""
    if parallel != 1:
        raise ValueError(PARALLEL_UNSAFE_MESSAGE)

    tests = discover_tests()
    if not tests:
        print(f"  No torture tests found in {TORTURE_TESTS_DIR}")
        return []

    print(
        f"\nriscv-torture ({len(tests)} tests, mem-config={mem_config}, paged={paged})"
    )

    sources = {src.stem for src in tests}
    references = {
        ref.stem
        for ref in TORTURE_REFERENCES_DIR.glob("*.reference_output")
        if ref.is_file()
    }
    if sources != references:
        return [
            TestResult(
                name,
                "FAIL",
                "Missing reference" if name in sources else "Missing source",
            )
            for name in sorted(sources ^ references)
        ]

    results = []
    for test_src in tests:
        result = run_single_test(test_src, simulator, mem_config, paged)
        results.append(result)
        _print_result(result)

    return results


# =============================================================================
# Pytest Integration
# =============================================================================


@pytest.mark.cocotb
@pytest.mark.slow
class TestRiscvTorture:
    """riscv-torture random instruction tests."""

    def test_riscv_torture(self, capsys: Any) -> None:
        """Run all riscv-torture tests."""
        os.environ["SIM"] = "verilator"
        with capsys.disabled():
            print("\nRunning riscv-torture tests...")
            results = run_all_tests("verilator")

        if not results:
            pytest.fail("No torture tests found (generate with generate_tests.py)")
        failed = [r for r in results if r.status != "PASS"]
        if failed:
            msg = "\n".join(f"  {r.test_name}: {r.message}" for r in failed)
            pytest.fail(f"{len(failed)} torture test(s) failed:\n{msg}")


# =============================================================================
# Standalone CLI
# =============================================================================


def main() -> int:
    """Run riscv-torture tests on FROST."""
    parser = argparse.ArgumentParser(
        description="Run riscv-torture tests on FROST",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s --all
  %(prog)s --test test_001
""",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--all",
        action="store_true",
        help="Run all torture tests",
    )
    group.add_argument(
        "--test",
        metavar="NAME",
        help="Run a single test by name (without .S extension)",
    )
    group.add_argument(
        "--list",
        action="store_true",
        help="List available torture tests",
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
        "--paged",
        action="store_true",
        help=(
            "Run the tests in S-mode under Sv39 and verify a nonidentity "
            "DDR alias. Requires --mem-config ddr."
        ),
    )
    args = parser.parse_args()
    if args.parallel != 1:
        parser.error(PARALLEL_UNSAFE_MESSAGE)
    if args.paged and args.mem_config != "ddr":
        parser.error("--paged requires --mem-config ddr")

    tests_dir = TORTURE_TESTS_DIR

    if args.list:
        tests = discover_tests()
        if not tests:
            print(f"No torture tests found in {tests_dir}/")
            return 0
        print(f"Torture tests ({len(tests)}):")
        for t in tests:
            ref = get_reference_path(t)
            ref_status = "ref" if ref.exists() else "NO REF"
            print(f"  {t.stem:40s} [{ref_status}]")
        return 0

    error = suite_guard.missing_checkout(
        "riscv-tests (torture includes its env headers)",
        ENV_HEADER,
    )
    if error:
        print(error)
        return 1

    if args.test:
        test_path = tests_dir / f"{args.test}.S"
        if not test_path.exists():
            print(f"Error: Test not found: {test_path}")
            return 1

        print(
            f"=== riscv-torture: {args.test} "
            f"(mem-config={args.mem_config}, paged={args.paged}) ==="
        )
        result = run_single_test(test_path, "verilator", args.mem_config, args.paged)
        _print_result(result)
        return 0 if result.status == "PASS" else 1

    # All tests mode
    print("=" * 60)
    print("riscv-torture Test Results")
    print(
        f"Simulator: verilator   Memory config: {args.mem_config}   Paged: {args.paged}"
    )
    print("=" * 60)

    all_results = run_all_tests(
        "verilator",
        parallel=args.parallel,
        mem_config=args.mem_config,
        paged=args.paged,
    )

    n_pass = sum(1 for r in all_results if r.status == "PASS")
    n_fail = sum(1 for r in all_results if r.status == "FAIL")

    print()
    print("=" * 60)
    print(f"Summary: {n_pass} PASS, {n_fail} FAIL")
    print("=" * 60)

    failed = [r for r in all_results if r.status == "FAIL"]
    if failed:
        print("\nFailed tests:")
        for r in failed:
            print(f"  {r.test_name}")
            if r.message:
                for line in r.message.split("\n"):
                    print(f"    {line}")

    error = suite_guard.no_tests_ran("riscv-torture", n_pass, n_fail)
    if error:
        print(error)
        return 1
    return 1 if n_fail > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
