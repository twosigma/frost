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

"""Run riscv-arch-test cases and compare their signatures with Spike references.

The ISA runners share build directories, so clean tests/ before each run. From
the repository root:

    ./scripts/frost.py run make -C tests clean
    ./scripts/frost.py run python3 tests/test_arch_compliance.py --extensions I M
    ./scripts/frost.py run python3 tests/test_arch_compliance.py --all
    ./scripts/frost.py run python3 tests/test_arch_compliance.py --test rv64i_m/I/src/addw-01.S
    ./scripts/frost.py run python3 tests/test_arch_compliance.py --test rv32i_m/F/src/fadd_b1-01.S
    ./scripts/frost.py run python3 tests/test_arch_compliance.py --mem-config ddr --fd-ddr-shard 1/3

Every test runs on the RV64 core, including the F and D tests that RV32 and
RV64 share, which the suite keeps under rv32i_m. The pytest entry point
(TestArchCompliance) is marked slow and reads the memory tier from
FROST_ARCH_MEM_CONFIG.
"""

import argparse
import os
import re
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from coverage_report import record_run

import suite_guard
from test_run_cocotb import CocotbRunner, run_in_process_group

# Directory layout
TESTS_DIR = Path(__file__).parent.resolve()
REPO_ROOT = TESTS_DIR.parent
ARCH_TEST_APP_DIR = REPO_ROOT / "sw" / "apps" / "arch_test"
ARCH_TEST_DIR = ARCH_TEST_APP_DIR / "riscv-arch-test"
REFERENCES_DIR = ARCH_TEST_APP_DIR / "references"

SUITE_ROOT = ARCH_TEST_DIR / "riscv-test-suite"
# The bench writes each test's signature here (run_simulation).
SIGNATURE_FILE = TESTS_DIR / "arch_signature.txt"

# rv32i_m holds F and D tests shared with RV64; rv64i_m holds RV64-only
# tests. Select only RVTEST_ISA strings naming RV64 and .S files directly in
# src/, excluding nested *_b15 sets. Keep this mapping aligned with
# EXTENSION_SUITES in sw/apps/arch_test/generate_references.py.
DEFAULT_SUITES = ("rv64i_m",)
EXTENSION_SUITES: dict[str, tuple[str, ...]] = {
    "F": ("rv64i_m", "rv32i_m"),
    "D": ("rv64i_m", "rv32i_m"),
    "Zvk": ("rv32i_m",),
    # The Zfh tests live in rv32i_m and declare RV64 too.
    "Zfh": ("rv32i_m",),
}

# The Zvk directory includes ShangMi as well as AES, SHA-2, GHASH and bit
# operations. Its references require VECTOR=1 and VLEN=128. Select individual
# tests with --test and --mem-config ddr; the default scalar matrix skips Zvk.
# Each test turns on mstatus.VS itself. VECTOR_ARCH replaces the Makefile's
# ARCH; keep it equal to FROST_VECTOR_MARCH in generate_references.py.
VECTOR_EXTENSIONS = {"Zvk"}
VECTOR_ARCH = "rv64imafdcv_zicsr_zifencei_zvbb_zvbc_zvkg_zvkned_zvknhb_zvkt"

# The suite's extension directories that FROST runs.
SUPPORTED_EXTENSIONS = [
    "I",
    "M",
    "A",
    "F",
    "D",
    "C",
    "B",
    "K",
    "Zicond",
    "Zifencei",
    "privilege",
    # No F_Zcf: C.FLW/C.FSW are exactly the slots RV64C reinterprets as
    # C.LD/C.SD, so Zcf is RV32-only.
    "D_Zcd",
    "hints",
    # Zicboz's cbo.zero; the pinned suite has no RV64 Zicbom tests.
    "CMO",
    # Zfa (F and D forms), and the Zfhmin subset of Zfh.
    "F_Zfa",
    "D_Zfa",
    "Zfh",
    "Zimop",
    # No Zcmop: each c.mop.n case copies the signature pointer into x[n]
    # (TEST_CMOP_OP: mv destreg, swreg) and stores it, so its signature holds
    # link-map addresses that differ between the Spike and FROST builds.
    # c.mop.1-15 are compared with Sail in verif/testrig/traces and checked
    # by the full-core mops and exhaustive rvc_decompressor tests.
]

# Extensions FROST implements only in part: extension -> test-name prefixes to
# run. Extensions not listed are not filtered here.
# K supplies Zbkb tests (pack/packh/packw/brev8; zip and unzip are RV32-only).
# B supplies Zbc/Zbkc tests. Zbkx, AES, SHA, SM3, and SM4 are unsupported.
# privilege: FROST implements M, S, and U modes but no hypervisor. The envcfg
# tests are left out: they declare Ssdtso, which FROST does not implement.
# CMO supplies the Zicboz cbo.zero test.
EXTENSION_TEST_FILTERS: dict[str, set[str]] = {
    "K": {"pack", "packh", "packw", "brev8"},
    "privilege": {"ebreak", "ecall", "misalign"},
    "CMO": {"cbo.zero"},
    # Zfh supplies the Zfhmin tests (FLH/FSH, FMV.X.H/FMV.H.X, FCVT between H and
    # S/D); FROST has no other Zfh instruction.
    "Zfh": {
        "flh",
        "fsh",
        "fmv.x.h",
        "fmv.h.x",
        "fcvt.s.h",
        "fcvt.h.s",
        "fcvt.d.h",
        "fcvt.h.d",
    },
}

# Tests excluded by filename prefix. The C directory's Zcb tests
# (clbu/clh/csb/cmul/...) run: FROST implements Zcb.
# Zvk: five of the 37 tests in the pinned suite trap on Spike at RV64 and then
# loop at address 0. vandn.vx, vrol.vx and vror.vx load their scalar operand into
# the register that holds the test's data pointer, and vsha2ch-e32 and
# vsha2cl-e32 give the vector SHA-2 instructions overlapping operands, which are
# illegal. Five more exercise unimplemented SM3/SM4 instructions; 27 remain.
EXTENSION_TEST_EXCLUDES: dict[str, set[str]] = {
    "Zvk": {
        "vandn.vx",
        "vrol.vx",
        "vror.vx",
        "vsha2ch-e32",
        "vsha2cl-e32",
        "vsm3c",
        "vsm3me",
        "vsm4k",
        "vsm4r",
    },
}

# The DDR tier performs misaligned loads and stores in hardware (the CPU's
# misaligned-access engine); low BRAM traps them. The privilege tests of that
# trap therefore have a DDR-tier reference from Sail with misaligned loads and
# stores supported in DDR, under references_ddr/. Keep equal to
# DDR_MISALIGNED_TESTS in generate_references.py.
DDR_REFERENCES_DIR = ARCH_TEST_APP_DIR / "references_ddr"
DDR_MISALIGNED_TESTS = {
    f"rv64i_m/privilege/src/misalign-{op}-01.S"
    for op in ("lh", "lhu", "lw", "lwu", "ld", "sh", "sw", "sd")
}


# cbo.zero signatures depend on begin_signature modulo the block size; their
# Spike references use a block-aligned bound. Keep equal to
# BLOCK_ALIGNED_SIGNATURE_EXTENSIONS in generate_references.py.
BLOCK_ALIGNED_SIGNATURE_EXTENSIONS = {"CMO"}
CBO_BLOCK_BYTES = 64

# Extension discovery omits tests above this many cases (inst_ labels) unless
# --no-sim-filter (CLI) or include_all=True (API) is given.
SIM_MAX_TEST_CASES = 5000

# Pinned F/D files above the regular extension run's 5,000-label limit.
FD_LONG = {
    "rv32i_m/D/src/fadd.d_b11-01.S",
    "rv32i_m/D/src/fmadd.d_b1-01.S",
    "rv32i_m/D/src/fmsub.d_b1-01.S",
    "rv32i_m/D/src/fnmadd.d_b1-01.S",
    "rv32i_m/D/src/fnmsub.d_b1-01.S",
    "rv32i_m/D/src/fssub.d_b11-01.S",
    "rv32i_m/F/src/fadd_b11-01.S",
    "rv32i_m/F/src/fmadd_b1-01.S",
    "rv32i_m/F/src/fmsub_b1-01.S",
    "rv32i_m/F/src/fnmadd_b1-01.S",
    "rv32i_m/F/src/fnmsub_b1-01.S",
    "rv32i_m/F/src/fsub_b11-01.S",
}
# Overflowed low BRAM when linking the pinned sources in the CI image. Retain
# every BRAM attempt, even for files also selected by the optional DDR run.
FD_BRAM_OVERFLOW = {
    "rv32i_m/D/src/fdiv.d_b9-01.S",
    "rv32i_m/D/src/fmadd.d_b8-01.S",
    "rv32i_m/D/src/fmsub.d_b8-01.S",
    "rv32i_m/D/src/fmul.d_b9-01.S",
    "rv32i_m/D/src/fnmadd.d_b8-01.S",
    "rv32i_m/D/src/fnmsub.d_b8-01.S",
    "rv32i_m/F/src/fadd_b8-01.S",
    "rv32i_m/F/src/fdiv_b8-01.S",
    "rv32i_m/F/src/fmadd_b8-01.S",
    "rv32i_m/F/src/fmsub_b8-01.S",
    "rv32i_m/F/src/fmul_b8-01.S",
    "rv32i_m/F/src/fnmadd_b8-01.S",
    "rv32i_m/F/src/fnmsub_b8-01.S",
    "rv32i_m/F/src/fsub_b8-01.S",
}

# Each shard has two long F and two long D files. Combining them with the
# BRAM overflows gives about 25 minutes of measured work per shard.
FD_DDR_SHARDS: dict[str, tuple[str, ...]] = {
    "1/3": (
        "rv32i_m/D/src/fadd.d_b11-01.S",
        "rv32i_m/D/src/fmsub.d_b8-01.S",
        "rv32i_m/D/src/fnmadd.d_b8-01.S",
        "rv32i_m/D/src/fssub.d_b11-01.S",
        "rv32i_m/F/src/fmadd_b1-01.S",
        "rv32i_m/F/src/fmsub_b1-01.S",
        "rv32i_m/F/src/fnmadd_b8-01.S",
        "rv32i_m/F/src/fnmsub_b8-01.S",
    ),
    "2/3": (
        "rv32i_m/D/src/fdiv.d_b9-01.S",
        "rv32i_m/D/src/fmadd.d_b1-01.S",
        "rv32i_m/D/src/fnmadd.d_b1-01.S",
        "rv32i_m/F/src/fadd_b11-01.S",
        "rv32i_m/F/src/fadd_b8-01.S",
        "rv32i_m/F/src/fdiv_b8-01.S",
        "rv32i_m/F/src/fmadd_b8-01.S",
        "rv32i_m/F/src/fmul_b8-01.S",
        "rv32i_m/F/src/fnmsub_b1-01.S",
    ),
    "3/3": (
        "rv32i_m/D/src/fmadd.d_b8-01.S",
        "rv32i_m/D/src/fmsub.d_b1-01.S",
        "rv32i_m/D/src/fmul.d_b9-01.S",
        "rv32i_m/D/src/fnmsub.d_b1-01.S",
        "rv32i_m/D/src/fnmsub.d_b8-01.S",
        "rv32i_m/F/src/fmsub_b8-01.S",
        "rv32i_m/F/src/fnmadd_b1-01.S",
        "rv32i_m/F/src/fsub_b11-01.S",
        "rv32i_m/F/src/fsub_b8-01.S",
    ),
}

# Per-test simulation timeout in seconds; FROST_ARCH_SIM_TIMEOUT_SEC overrides it.
# This and the cycle budget in run_simulation cover the largest DDR tests,
# including the fused multiply-add *_b1 sets in FD_DDR_SHARDS.
ARCH_SIM_TIMEOUT_SEC = int(os.environ.get("FROST_ARCH_SIM_TIMEOUT_SEC", "3600"))

# --mem-config sets the Makefile's MEM_CONFIG, selecting linker script and crt0.
#   bram   - code, data, and signature in low BRAM (pure ISA conformance).
#   icache - code in DDR (the L1I fetch path under test), data and signature in
#            low BRAM (isolates instruction fetch from the D-side cached tier).
#   ddr    - code, data, and signature in DDR (also exercises the D-side cached
#            tier on every load and store); the default.
MEM_CONFIGS = ("bram", "icache", "ddr")
# Low BRAM is Harvard: outside Debug Mode, CPU stores reach only its data
# copy, never the instruction copy that fetch reads (hw/rtl/README.md), so
# self-modifying code cannot run there. These extensions run in the icache
# and ddr tiers, where code lives in DDR.
BRAM_UNSUPPORTED_EXTENSIONS = frozenset({"Zifencei"})
DEFAULT_MEM_CONFIG = "ddr"
PARALLEL_UNSAFE_MESSAGE = (
    "parallel execution is disabled: workers share application outputs, memory-image "
    "symlinks, and simulator build/results paths; use --parallel 1"
)


@dataclass
class TestResult:
    """Result of a single architecture test."""

    __test__ = False

    test_name: str
    extension: str
    status: str  # "PASS", "FAIL", "SKIP"
    message: str = ""


def _count_test_cases(test_src: Path) -> int:
    """Count inst_ labels in a test file (proxy for test case count)."""
    count = 0
    with open(test_src) as f:
        for line in f:
            if line.startswith("inst_"):
                count += 1
    return count


def declares_rv64(test_src: Path) -> bool:
    """Return True if the test's RVTEST_ISA string lists an RV64 ISA."""
    match = re.search(r'RVTEST_ISA\("([^"]*)"\)', test_src.read_text(errors="replace"))
    return match is not None and "RV64" in match.group(1)


def discover_tests(extension: str, include_all: bool = False) -> list[Path]:
    """Find the RV64 .S test files for an extension.

    Tests come from the extension's EXTENSION_SUITES directories. If the
    extension has a filter in EXTENSION_TEST_FILTERS, only tests whose
    filename (without numeric suffix) matches a filter prefix are returned.

    Unless include_all is True, tests with more than SIM_MAX_TEST_CASES cases
    are left out as too slow to simulate.
    """
    tests: list[Path] = []
    for suite in EXTENSION_SUITES.get(extension, DEFAULT_SUITES):
        src_dir = SUITE_ROOT / suite / extension / "src"
        if src_dir.is_dir():
            tests.extend(t for t in sorted(src_dir.glob("*.S")) if declares_rv64(t))
    allowed_prefixes = EXTENSION_TEST_FILTERS.get(extension)
    if allowed_prefixes is not None:
        tests = [
            t
            for t in tests
            if any(t.stem.startswith(prefix) for prefix in allowed_prefixes)
        ]
    excluded_prefixes = EXTENSION_TEST_EXCLUDES.get(extension)
    if excluded_prefixes is not None:
        tests = [
            t
            for t in tests
            if not any(t.stem.startswith(prefix) for prefix in excluded_prefixes)
        ]
    if not include_all:
        filtered = []
        for t in tests:
            count = _count_test_cases(t)
            if count > SIM_MAX_TEST_CASES:
                print(
                    f"  Skipping {t.stem} ({count} test cases > {SIM_MAX_TEST_CASES} limit)"
                )
            else:
                filtered.append(t)
        tests = filtered
    return tests


def select_shard(tests: list[Path], shard: int, shard_count: int) -> list[Path]:
    """Return shard number `shard` (1-based) of `shard_count`, balanced by case count.

    Tests are dealt largest first to the shard with the fewest cases so far,
    so the shards take similar simulation time. The split depends only on the
    test list, so every CI job computes the same partition.
    """
    loads = [0] * shard_count
    members: list[list[Path]] = [[] for _ in range(shard_count)]
    sized = sorted(
        ((_count_test_cases(t), t) for t in tests),
        key=lambda item: (-item[0], str(item[1])),
    )
    for cases, test in sized:
        index = loads.index(min(loads))
        members[index].append(test)
        loads[index] += cases
    return sorted(members[shard - 1])


def get_reference_path(test_src: Path, mem_config: str = "bram") -> Path:
    """Return the reference signature path for a test source file.

    References live under references/{suite}/{extension}/{test}.reference_output
    and come from generate_references.py, run with the image's pinned Spike. The
    suite name comes from the test's own path. In the ddr tier, the
    DDR_MISALIGNED_TESTS use their Sail reference under references_ddr/.
    """
    # Path shape: .../riscv-test-suite/{SUITE}/{EXT}/src/[{subdir}/]{test}.S
    rel = test_src.relative_to(SUITE_ROOT)
    suite_name, ext_name = rel.parts[:2]
    root = (
        DDR_REFERENCES_DIR
        if mem_config == "ddr" and rel.as_posix() in DDR_MISALIGNED_TESTS
        else REFERENCES_DIR
    )
    return root / suite_name / ext_name / f"{test_src.stem}.reference_output"


def compile_test(
    test_src: Path, mem_config: str = DEFAULT_MEM_CONFIG, extension: str = ""
) -> tuple[bool, str]:
    """Compile an arch test; return (success, combined_make_output).

    mem_config selects the linker script and crt0 through MEM_CONFIG. The caller
    uses the output to distinguish low-BRAM overflow from other build failures.
    """
    env = dict(os.environ)
    subprocess.run(
        ["make", "clean"],
        check=True,
        cwd=ARCH_TEST_APP_DIR,
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )

    rel_src = test_src.relative_to(ARCH_TEST_APP_DIR)
    arch = [f"ARCH={VECTOR_ARCH}"] if extension in VECTOR_EXTENSIONS else []
    result = subprocess.run(
        ["make", f"TEST_SRC={rel_src}", f"MEM_CONFIG={mem_config}", *arch],
        cwd=ARCH_TEST_APP_DIR,
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    return result.returncode == 0, result.stdout + result.stderr


def elf_symbols(elf: Path) -> dict[str, int]:
    """Return the addresses of an ELF's symbols."""
    nm = os.environ.get("RISCV_PREFIX", "riscv64-linux-") + "nm"
    symbols = {}
    for line in subprocess.run(
        [nm, str(elf)], capture_output=True, text=True, check=True
    ).stdout.splitlines():
        fields = line.split()
        if len(fields) == 3:
            symbols[fields[2]] = int(fields[0], 16)
    return symbols


def signature_symbol(elf: Path, name: str) -> int:
    """Return the address of one signature symbol."""
    return elf_symbols(elf)[name]


def signature_location(elf: Path) -> tuple[int, int]:
    """Return the low-BRAM byte address and the length of a test's signature.

    RVMODEL_HALT (model_test.h) leaves the signature at frost_bram_signature,
    and begin_signature and end_signature bound it.
    """
    symbols = elf_symbols(elf)
    return (
        symbols["frost_bram_signature"],
        symbols["end_signature"] - symbols["begin_signature"],
    )


def run_simulation(
    coverage_label: str = "arch_test",
) -> subprocess.CompletedProcess[str] | None:
    """Simulate the compiled test; return the result, or None on timeout.

    When the test passes, the bench reads its signature from the data BRAM
    and writes it to SIGNATURE_FILE, a line of words per run.
    coverage_label names the run's coverage file under FROST_COVERAGE=1.
    Simulator errors and timeouts print their captured diagnostics.
    """
    runner = CocotbRunner(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name=None,  # compile_test builds the image before this runs
    )
    runner.coverage_label = coverage_label

    os.environ["SIM"] = "verilator"
    env = runner.setup_environment()
    env.setdefault("FROST_NIC_MAC_CLOCKS", "0")
    # One run: the real-program jobs reset and rerun the BRAM programs, and
    # the cpu_top_writethrough and bram_reload benches check that a CPU reset
    # empties the read caches.
    env["COCOTB_NUM_RUNS"] = "1"
    # The boot stub uses 256 KiB low BRAM. MEM_CONFIG selects which test
    # sections the DDR model preloads from sw_ddr.mem; see MEMORY_CONFIGS.
    sim_build_dir = runner._get_sim_build_dir(env)
    env["COCOTB_MAX_CYCLES"] = "10000000"
    SIGNATURE_FILE.unlink(missing_ok=True)
    address, length = signature_location(ARCH_TEST_APP_DIR / "sw.elf")
    env["FROST_ARCH_SIGNATURE"] = f"{address:#x}:{length:#x}"
    env["FROST_ARCH_SIGNATURE_FILE"] = str(SIGNATURE_FILE)

    original_dir = os.getcwd()
    os.chdir(TESTS_DIR)

    try:
        # Clean only when the existing Verilator build cannot be reused (a
        # different toplevel, cocotb installation, or FROST_VERILATOR_EXTRA_ARGS).
        needs_clean = runner._verilator_needs_rebuild(sim_build_dir)
        if needs_clean:
            subprocess.run(["make", "clean"], check=True, env=env)

        for mem_name in ("sw.mem", "sw64.mem", "sw_ddr.mem"):
            mem_path = Path(mem_name)
            if mem_path.exists() or mem_path.is_symlink():
                mem_path.unlink()
            mem_path.symlink_to(ARCH_TEST_APP_DIR / mem_name)

        pythonpath = env.get("PYTHONPATH", "")
        cmd = (
            f"export PYTHONPATH='{pythonpath}' && "
            f"make COCOTB_TEST_MODULES='cocotb_tests.test_real_program' "
            f"TOPLEVEL=frost"
        )
        record_run(env)
        result = run_in_process_group(
            ["bash", "-c", cmd], env=env, timeout=ARCH_SIM_TIMEOUT_SEC
        )

        if result.returncode == 0:
            runner._update_verilator_toplevel_marker(sim_build_dir)
        else:
            print((result.stdout or "") + (result.stderr or ""), flush=True)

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


def read_signatures(path: Path) -> list[list[str]]:
    """Return the signature the bench read after each passing run.

    The bench writes a line of 8-digit hex words per run, so a run whose
    signature is missing cannot hide behind another run's.
    """
    if not path.exists():
        return []
    return [line.split() for line in path.read_text().splitlines()]


def load_reference(ref_path: Path) -> list[str]:
    """Read a reference signature as lowercase hex words, skipping blank lines."""
    lines = []
    for line in ref_path.read_text().splitlines():
        stripped = line.strip()
        if stripped:
            lines.append(stripped.lower())
    return lines


def compare_signatures(actual: list[str], expected: list[str]) -> tuple[bool, str]:
    """Compare actual vs expected signatures, return (match, diff_message)."""
    if actual == expected:
        return True, ""

    # Report the word counts first, so a length mismatch (a truncated or
    # misextracted signature) stands out even when few words differ.
    diff_lines = [f"  (actual={len(actual)} words, expected={len(expected)} words)"]
    max_len = max(len(actual), len(expected))
    shown = 0
    for i in range(max_len):
        act = actual[i] if i < len(actual) else "<missing>"
        exp = expected[i] if i < len(expected) else "<missing>"
        if act != exp:
            diff_lines.append(f"  word {i}: got {act}, expected {exp}")
            shown += 1
            if shown >= 5:
                diff_lines.append("  ... and more")
                break

    return False, "\n".join(diff_lines)


def run_single_test(
    test_src: Path, extension: str, mem_config: str = DEFAULT_MEM_CONFIG
) -> TestResult:
    """Build, simulate, and verify a single arch test in the given mem config."""
    test_name = test_src.stem

    ref_path = get_reference_path(test_src, mem_config)
    if not ref_path.exists():
        # A FAIL, so tests that a suite update adds cannot pass unchecked.
        return TestResult(
            test_name,
            extension,
            "FAIL",
            f"No reference output ({ref_path.name}); generate it with "
            "sw/apps/arch_test/generate_references.py",
        )

    if mem_config == "bram" and extension in BRAM_UNSUPPORTED_EXTENSIONS:
        return TestResult(
            test_name,
            extension,
            "SKIP",
            "self-modifying code needs code in DDR (low BRAM is Harvard); "
            "run with --mem-config ddr",
        )

    compiled, compile_out = compile_test(test_src, mem_config, extension)
    if not compiled:
        # In the bram and icache tiers, a linker region overflow means the test
        # does not fit in low BRAM (95 KiB of code, 1 KiB reserved for debug,
        # and 160 KiB of data and stack), assuming icache code fits its 64 MiB
        # DDR region. Report SKIP and identify the tier with enough space.
        if mem_config != "ddr" and (
            "will not fit in region" in compile_out or "overflowed by" in compile_out
        ):
            if (
                mem_config == "bram"
                and extension in ("F", "D")
                and (
                    test_src.relative_to(SUITE_ROOT).as_posix() not in FD_BRAM_OVERFLOW
                )
            ):
                return TestResult(
                    test_name,
                    extension,
                    "FAIL",
                    "Unexpected overflow in the regular BRAM tests",
                )
            return TestResult(
                test_name,
                extension,
                "SKIP",
                f"exceeds low-BRAM capacity ({mem_config}); run with --mem-config ddr",
            )
        return TestResult(test_name, extension, "FAIL", "Compilation failed")

    # The CMO references assume a block-aligned begin_signature (see
    # BLOCK_ALIGNED_SIGNATURE_EXTENSIONS in generate_references.py).
    if extension in BLOCK_ALIGNED_SIGNATURE_EXTENSIONS:
        begin = signature_symbol(ARCH_TEST_APP_DIR / "sw.elf", "begin_signature")
        if begin % CBO_BLOCK_BYTES:
            return TestResult(
                test_name,
                extension,
                "FAIL",
                f"begin_signature 0x{begin:x} is not {CBO_BLOCK_BYTES}-byte aligned",
            )

    result = run_simulation(coverage_label=f"arch_{extension}_{test_name}")
    if result is None:
        return TestResult(
            test_name,
            extension,
            "FAIL",
            f"Simulation timed out after {ARCH_SIM_TIMEOUT_SEC}s",
        )

    combined_output = (result.stdout or "") + (result.stderr or "")

    # Check returncode first: when cocotb hits max cycles, its error message
    # contains the literal '<<PASS>>' string (the marker it was searching for),
    # so checking the output text first would give a false positive.
    if result.returncode != 0:
        return TestResult(
            test_name,
            extension,
            "FAIL",
            f"Simulation error (exit code {result.returncode})",
        )

    if "<<PASS>>" not in combined_output:
        return TestResult(test_name, extension, "FAIL", "No <<PASS>> marker in output")

    actual_signatures = read_signatures(SIGNATURE_FILE)
    if not actual_signatures:
        return TestResult(test_name, extension, "FAIL", "The bench read no signature")

    expected_sig = load_reference(ref_path)
    for run, actual_sig in enumerate(actual_signatures, 1):
        if not actual_sig:
            return TestResult(
                test_name, extension, "FAIL", f"No signature data for run {run}"
            )
        match, diff_msg = compare_signatures(actual_sig, expected_sig)
        if not match:
            return TestResult(
                test_name,
                extension,
                "FAIL",
                f"Signature mismatch in run {run}:\n{diff_msg}",
            )
    return TestResult(test_name, extension, "PASS")


def run_named_tests(names: tuple[str, ...], mem_config: str) -> int:
    """Run explicit paths without discovery filters and require a pass for each."""
    passed = []
    for name in names:
        src = SUITE_ROOT / name
        if not src.is_file():
            print(f"Error: Test file not found: {name}")
            return 1
        if not declares_rv64(src):
            print(f"Error: {name} does not list RV64 in its RVTEST_ISA")
            return 1

        parts = Path(name).parts
        ext = parts[1] if len(parts) > 1 else "unknown"
        print(
            f"=== RISC-V Architecture Test: {name} (mem-config={mem_config}) ===",
            flush=True,
        )
        start = time.monotonic()
        result = run_single_test(src, ext, mem_config)
        _print_result(result)
        if len(names) > 1:
            print(f"  {name} took {time.monotonic() - start:.1f}s", flush=True)
        if result.status == "PASS" and (result.extension, result.test_name) == (
            ext,
            src.stem,
        ):
            passed.append(name)

    error = suite_guard.required_passes("riscv-arch-test", names, passed)
    if error:
        print(error)
        return 1
    return 0


def run_extension_tests(
    extension: str,
    parallel: int = 1,
    include_all: bool = False,
    mem_config: str = DEFAULT_MEM_CONFIG,
    shard: tuple[int, int] | None = None,
) -> list[TestResult]:
    """Run all tests for a given extension, or one (index, count) shard of them."""
    if parallel != 1:
        raise ValueError(PARALLEL_UNSAFE_MESSAGE)

    tests = discover_tests(extension, include_all=include_all)
    if shard is not None:
        tests = select_shard(tests, *shard)
    if not tests:
        print(f"  No tests found for extension {extension}")
        return []

    suites = ", ".join(EXTENSION_SUITES.get(extension, DEFAULT_SUITES))
    shard_text = f", shard {shard[0]}/{shard[1]}" if shard is not None else ""
    print(
        f"\nExtension: {extension} ({len(tests)} tests{shard_text}, "
        f"suites={suites}, mem-config={mem_config})"
    )

    results = []

    for test_src in tests:
        result = run_single_test(test_src, extension, mem_config)
        results.append(result)
        _print_result(result)

    return results


def _print_result(result: TestResult) -> None:
    """Print a single test result."""
    status_str = {
        "PASS": "PASS",
        "FAIL": "FAIL",
        "SKIP": "SKIP",
    }[result.status]
    line = f"  {result.test_name:40s} {status_str}"
    if result.message and result.status != "PASS":
        first_line = result.message.split("\n")[0]
        line += f"  ({first_line})"
    print(line)


# =============================================================================
# Pytest Integration
# =============================================================================


def test_optional_vector_suite_matches_references() -> None:
    """The vector crypto tests have references and a matching reference build.

    The default scalar matrix skips the vector directory, which includes ShangMi.
    """
    import importlib.util

    path = ARCH_TEST_APP_DIR / "generate_references.py"
    spec = importlib.util.spec_from_file_location("generate_references", path)
    assert spec is not None and spec.loader is not None
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)

    assert VECTOR_EXTENSIONS == generator.VECTOR_EXTENSIONS
    assert VECTOR_ARCH == generator.FROST_VECTOR_MARCH
    assert EXTENSION_SUITES == generator.EXTENSION_SUITES
    assert EXTENSION_TEST_EXCLUDES == generator.EXTENSION_TEST_EXCLUDES
    for extension in VECTOR_EXTENSIONS:
        assert extension not in SUPPORTED_EXTENSIONS
        assert extension not in generator.SUPPORTED_EXTENSIONS
    if not SUITE_ROOT.is_dir():
        pytest.skip("riscv-arch-test submodule is not checked out")
    for extension in VECTOR_EXTENSIONS:
        tests = discover_tests(extension, include_all=True)
        assert tests, f"no {extension} tests found"
        missing = [t.name for t in tests if not get_reference_path(t).exists()]
        assert not missing, f"no Spike reference for {missing}"


def test_ddr_misaligned_references() -> None:
    """The DDR-tier misalign tests have Sail references that differ from Spike's."""
    import importlib.util

    path = ARCH_TEST_APP_DIR / "generate_references.py"
    spec = importlib.util.spec_from_file_location("generate_references", path)
    assert spec is not None and spec.loader is not None
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)

    assert DDR_MISALIGNED_TESTS == generator.DDR_MISALIGNED_TESTS
    assert DDR_REFERENCES_DIR == generator.DDR_REFERENCES_DIR
    # The suite's sources are in the riscv-arch-test submodule. The references
    # are in this repository and are checked without it.
    if SUITE_ROOT.is_dir():
        privilege = {
            t.relative_to(SUITE_ROOT).as_posix() for t in discover_tests("privilege")
        }
        assert DDR_MISALIGNED_TESTS <= privilege
    for rel in sorted(DDR_MISALIGNED_TESTS):
        src = SUITE_ROOT / rel
        ddr, bram = get_reference_path(src, "ddr"), get_reference_path(src, "bram")
        assert ddr.is_relative_to(DDR_REFERENCES_DIR) and ddr.exists(), rel
        assert bram.is_relative_to(REFERENCES_DIR) and bram.exists(), rel
        assert ddr.read_text() != bram.read_text(), f"{rel}: Sail and Spike agree"


def _check_fd_ddr_inventory(workflow: dict[Any, Any]) -> list[str]:
    """Check the opt-in step and its exact source union even without the submodule."""
    option = workflow[True]["workflow_dispatch"]["inputs"]["arch_ddr"]
    assert option["type"] == "boolean" and option["default"] is False
    job = workflow["jobs"]["test-arch-compliance"]
    (regular,) = (s for s in job["steps"] if "--extensions" in s.get("run", ""))
    assert "if" not in regular and "--no-sim-filter" not in regular["run"]
    assert "--extensions ${{ matrix.extensions }}" in regular["run"]
    assert "--mem-config ${{ matrix.mem_config }}" in regular["run"]
    assert "format('--shard {0}', matrix.shard)" in regular["run"]
    (step,) = (
        s
        for owner in workflow["jobs"].values()
        for s in owner.get("steps", [])
        if "--fd-ddr-shard" in s.get("run", "")
    )
    assert step in job["steps"]
    assert step["if"] == (
        "github.event_name == 'workflow_dispatch' && inputs.arch_ddr && matrix.fd_ddr_shard"
    )
    assert (
        "python3 tests/test_arch_compliance.py --mem-config ddr "
        "--fd-ddr-shard ${{ matrix.fd_ddr_shard }}" in step["run"]
    )
    rows = [
        row for row in job["strategy"]["matrix"]["include"] if "fd_ddr_shard" in row
    ]
    assert all(row["mem_config"] == "ddr" and row["coverage"] == 0 for row in rows)
    shards = [row["fd_ddr_shard"] for row in rows]
    assert (
        Counter(shards)
        == Counter(FD_DDR_SHARDS.keys())
        == Counter(["1/3", "2/3", "3/3"])
    )
    selected = [name for shard in shards for name in FD_DDR_SHARDS[shard]]
    assert (len(FD_LONG), len(FD_BRAM_OVERFLOW)) == (12, 14)
    assert FD_LONG.isdisjoint(FD_BRAM_OVERFLOW)
    error = suite_guard.required_passes(
        "F/D inventory", sorted(FD_LONG | FD_BRAM_OVERFLOW), selected
    )
    assert error is None, error
    assert sorted(len(names) for names in FD_DDR_SHARDS.values()) == [8, 9, 9]
    for names in FD_DDR_SHARDS.values():
        assert Counter(Path(name).parts[1] for name in FD_LONG.intersection(names)) == {
            "F": 2,
            "D": 2,
        }
    assert job["env"]["FROST_ARCH_SIM_TIMEOUT_SEC"] == "1200"
    assert step["env"]["FROST_ARCH_SIM_TIMEOUT_SEC"] == "3600"
    assert "-e FROST_ARCH_SIM_TIMEOUT_SEC" in step["run"]
    assert step["timeout-minutes"] == 195
    assert job["timeout-minutes"] == (
        "${{ github.event_name == 'workflow_dispatch' && inputs.arch_ddr && "
        "matrix.fd_ddr_shard && 315 || matrix.timeout_minutes || 120 }}"
    )
    for name in selected:
        src = SUITE_ROOT / name
        reference = (
            REFERENCES_DIR / Path(name).parent.parent / f"{src.stem}.reference_output"
        )
        assert get_reference_path(src, "ddr") == reference
        assert reference.stat().st_size > 0
    return selected


@pytest.mark.parametrize(
    ("mem_config", "excluded"),
    (("bram", BRAM_UNSUPPORTED_EXTENSIONS), ("ddr", {"F", "D"})),
    ids=["bram", "ddr"],
)
def test_arch_compliance_ci_coverage(mem_config: str, excluded: set[str]) -> None:
    """Check regular extension coverage and the separate opt-in DDR assignments."""
    import yaml  # type: ignore[import-untyped]

    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/ci.yml").read_text())
    jobs = workflow["jobs"]["test-arch-compliance"]["strategy"]["matrix"]["include"]
    selected = [
        (extension, job.get("shard"))
        for job in jobs
        if job["mem_config"] == mem_config
        for extension in job["extensions"].split()
    ]
    extensions = set(SUPPORTED_EXTENSIONS) - excluded
    assert Counter(selected) == Counter(
        (ext, part)
        for ext in extensions
        for part in (("1/3", "2/3", "3/3") if ext in ("F", "D") else (None,))
    )
    extra = _check_fd_ddr_inventory(workflow) if mem_config == "ddr" else []

    # Fast Python can run without the submodule. The required dependency job
    # checks its presence before invoking both parameters of this test.
    if SUITE_ROOT.is_dir():
        files = {ext: discover_tests(ext) for ext in extensions}
        assert all(files.values())
        assert sum(map(len, files.values())) == {"bram": 671, "ddr": 350}[mem_config]
        if mem_config == "ddr":
            ordinary = {src for paths in files.values() for src in paths}
            routed = {SUITE_ROOT / name for name in extra}
            assert len(ordinary | routed) == 376
            assert routed <= {
                src
                for ext in ("F", "D")
                for src in discover_tests(ext, include_all=True)
            }
        for ext in extensions:
            eligible = files[ext]
            assigned = []
            for name, shard in selected:
                if name != ext:
                    continue
                if shard is None:
                    assigned.extend(eligible)
                else:
                    index, total = map(int, shard.split("/"))
                    members = select_shard(eligible, index, total)
                    assert members
                    assigned.extend(members)
            assert Counter(assigned) == Counter(eligible)
        if mem_config == "bram":
            fd = {
                path.relative_to(SUITE_ROOT).as_posix()
                for ext in ("F", "D")
                for path in files[ext]
            }
            unfiltered = {
                path.relative_to(SUITE_ROOT).as_posix()
                for ext in ("F", "D")
                for path in discover_tests(ext, include_all=True)
            }
            assert unfiltered - fd == FD_LONG
            assert FD_BRAM_OVERFLOW <= fd
            assert (len(files["F"]), len(files["D"])) == (154, 168)
            assert len(fd - FD_BRAM_OVERFLOW) == 308


@pytest.mark.cocotb
@pytest.mark.slow
class TestArchCompliance:
    """RISC-V Architecture Compliance Tests (riscv-arch-test)."""

    EXTENSIONS = SUPPORTED_EXTENSIONS

    @pytest.mark.parametrize("extension", EXTENSIONS)
    def test_arch_compliance(self, extension: str, capsys: Any) -> None:
        """Run arch compliance tests for a single ISA extension.

        Parametrized by extension (not individual test) for manageable pytest output.
        The memory config defaults to ddr; override with FROST_ARCH_MEM_CONFIG.
        """
        os.environ["SIM"] = "verilator"
        mem_config = os.environ.get("FROST_ARCH_MEM_CONFIG", DEFAULT_MEM_CONFIG)
        with capsys.disabled():
            print(
                f"\nRunning arch compliance tests for extension {extension} "
                f"(mem-config={mem_config})..."
            )
            results = run_extension_tests(extension, mem_config=mem_config)

        failed = [r for r in results if r.status == "FAIL"]
        if failed:
            msg = "\n".join(f"  {r.test_name}: {r.message}" for r in failed)
            pytest.fail(f"{len(failed)} arch test(s) failed:\n{msg}")


# =============================================================================
# Standalone CLI
# =============================================================================


def main() -> int:
    """Run the selected arch tests and return the exit status."""
    parser = argparse.ArgumentParser(
        description="Run riscv-arch-test cases on FROST against Spike references",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Examples:
  %(prog)s --extensions I M
  %(prog)s --all
  %(prog)s --test rv64i_m/I/src/addw-01.S
  %(prog)s --test rv32i_m/F/src/fadd_b1-01.S
  %(prog)s --mem-config ddr --fd-ddr-shard 1/3

Available extensions: {", ".join(SUPPORTED_EXTENSIONS)}
""",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--extensions",
        nargs="+",
        metavar="EXT",
        help="Extensions to test (e.g., I M C F)",
    )
    group.add_argument(
        "--all",
        action="store_true",
        help="Run all supported extensions",
    )
    group.add_argument(
        "--test",
        metavar="PATH",
        help="Run a single test (path relative to riscv-test-suite, e.g., rv64i_m/I/src/addw-01.S)",
    )
    group.add_argument(
        "--fd-ddr-shard",
        choices=FD_DDR_SHARDS,
        help="Run one pinned shard of long or BRAM-overflowing F/D tests in DDR",
    )
    parser.add_argument(
        "--parallel",
        type=int,
        default=1,
        metavar="N",
        help="Number of workers; only 1 is supported",
    )
    parser.add_argument(
        "--shard",
        metavar="K/N",
        help="Run only shard K of N of each extension's tests, balanced by case count",
    )
    parser.add_argument(
        "--no-sim-filter",
        action="store_true",
        help="Also run tests with over 5000 cases (left out by default as too slow)",
    )
    parser.add_argument(
        "--mem-config",
        choices=MEM_CONFIGS,
        default=DEFAULT_MEM_CONFIG,
        help=(
            "Memory configuration: 'bram' (code, data, and signature in low BRAM), "
            "'icache' (code in DDR, data and signature in BRAM, to isolate "
            "instruction fetch), or 'ddr' (code, data, and signature in DDR, which "
            f"also exercises the D-side cached tier). Default: {DEFAULT_MEM_CONFIG}."
        ),
    )

    args = parser.parse_args()
    if args.parallel != 1:
        parser.error(PARALLEL_UNSAFE_MESSAGE)
    if args.fd_ddr_shard and (
        args.mem_config != "ddr" or args.shard is not None or args.no_sim_filter
    ):
        parser.error("--fd-ddr-shard requires DDR and takes no other filters")
    shard = None
    if args.shard is not None:
        match = re.fullmatch(r"(\d+)/(\d+)", args.shard)
        if not match or not 1 <= int(match.group(1)) <= int(match.group(2)):
            parser.error("--shard must be K/N with 1 <= K <= N")
        if args.test:
            parser.error("--shard applies to --extensions and --all, not --test")
        shard = (int(match.group(1)), int(match.group(2)))

    error = suite_guard.missing_checkout("riscv-arch-test", SUITE_ROOT)
    if error:
        print(error)
        return 1

    if args.test is not None:
        return run_named_tests((args.test,), args.mem_config)
    if args.fd_ddr_shard:
        return run_named_tests(FD_DDR_SHARDS[args.fd_ddr_shard], args.mem_config)

    # Multi-extension mode
    extensions = SUPPORTED_EXTENSIONS if args.all else args.extensions

    for ext in extensions:
        ext_suites = EXTENSION_SUITES.get(ext, DEFAULT_SUITES)
        if not any((SUITE_ROOT / suite / ext).is_dir() for suite in ext_suites):
            print(f"Warning: Extension '{ext}' not found in test suite")

    print("=" * 60)
    print("RISC-V Architecture Test Results")
    suites = sorted(
        {s for ext in extensions for s in EXTENSION_SUITES.get(ext, DEFAULT_SUITES)}
    )
    print(f"Suites: {', '.join(suites)}")
    print(f"Extensions: {', '.join(extensions)}")
    print(f"Memory config: {args.mem_config}")
    print("=" * 60)

    all_results: list[TestResult] = []
    for ext in extensions:
        results = run_extension_tests(
            ext,
            parallel=args.parallel,
            include_all=args.no_sim_filter,
            mem_config=args.mem_config,
            shard=shard,
        )
        if not any(r.status != "SKIP" for r in results) and not (
            args.mem_config == "bram" and ext in BRAM_UNSUPPORTED_EXTENSIONS
        ):
            print(f"Error: no riscv-arch-test test ran for {ext} (shard={shard})")
            return 1
        all_results.extend(results)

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
            print(f"  [{r.extension}] {r.test_name}")
            if r.message:
                for line in r.message.split("\n"):
                    print(f"    {line}")

    error = suite_guard.no_tests_ran("riscv-arch-test", n_pass, n_fail)
    if error:
        print(error)
        return 1
    return 1 if n_fail > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
