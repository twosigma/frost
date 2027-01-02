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

"""Check architecture signatures against Spike, Sail and X3 expectations.

The ISA runners share build directories, so clean tests/ before each run. From
the repository root:

    ./scripts/frost.py cocotb arch_compliance --extensions Zcmop --mem-config bram
    ./scripts/frost.py cocotb arch_compliance --extensions b15 vm_sv39 --mem-config ddr
    ./scripts/frost.py cocotb arch_compliance --extensions Zfa_H --mem-config ddr
    ./scripts/frost.py cocotb arch_compliance --extensions I M
    ./scripts/frost.py cocotb arch_compliance --all
    ./scripts/frost.py cocotb arch_compliance --test rv64i_m/I/src/addw-01.S
    ./scripts/frost.py cocotb arch_compliance --test rv32i_m/F/src/fadd_b1-01.S
    ./scripts/frost.py cocotb arch_compliance --mem-config ddr --fd-ddr-shard 1/3
    ./scripts/frost.py cocotb arch_compliance --zvk-shard bits --mem-config ddr --vlen 256
    ./scripts/frost.py cocotb arch_compliance --zvk-shard aes --mem-config ddr --vlen 512
    ./scripts/frost.py cocotb arch_compliance --zvk-shard keys sha vx --mem-config ddr --vlen 256

For the counted Zvk checks, enable arch_zvk on a regular manual CI run.
Three DDR jobs run --zvk-shard bits aes keys sha vx, one width per job.
The shards share a traced VECTOR=1 build at 128, 256 or 512 bits. The aes
shard checks final and middle rounds in both .vs and .vv forms, including
additional 128-bit blocks processed by one instruction at wider VLENs.
The keys shard covers AES key scheduling, vaesz and GCM. The sha shard
checks SHA-256 and SHA-512 and runs a separate illegal-overlap program.
The vx shard covers AND-NOT and both rotates. Only these counted runs use
local register corrections for five SHA and three VX inputs. Each file must
match Spike at that width and retire exactly its active operations. At 128
also compare every available pin. The three e64 SHA files at 128 are fill
controls with zero retirements. SHA-512 coverage requires 256 and 512.

Every ACT case runs on the RV64 core, including the F and D tests that RV32 and
RV64 share, which the suite keeps under rv32i_m. The pytest entry point
(TestArchCompliance) is marked slow and reads the memory tier from
FROST_ARCH_MEM_CONFIG.

The pinned CMO and A suites exercise cbo.zero and AMOs. For the separate
cached DDR profile checks run ./scripts/frost.py cocotb rva23_cached_memory,
which runs seven tests, or append --testcase zic64b, ziccif, ziccrse, ziccamoa
or za64rs to select one extension matrix. Append --testcase 'test_byte_.*' for
the two byte matrices. These FROST companions do not contribute to ACT
signature counts.

The opt-in X3 DDR privilege companion uses the rva23_priv_test cocotb
entry point documented in sw/apps/rva23_priv_test/README.md. Its Fast
Python checks live here, outside ACT discovery and reference selection.

The independent VM signature tests below check the profile selection and
the low RAM oracle for separate DDR programs. They add no ACT references.

Fast tests also check the vector companions' profiles and signature, and
compare the crypto interrupt firmware's operand seeding and known answers
with the vector oracle.
Select `vec_arch_test_v256` or `vec_arch_test_v128` in the cocotb runner.
"""

import argparse
import ast
import importlib.util
import json
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import batched
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import ModuleType, SimpleNamespace
from typing import Any
from xml.etree import ElementTree

import pytest

from coverage_report import record_run
from sim_rvy import resolve_rvy_args, rvy_enabled

import suite_guard
from test_run_cocotb import TEST_REGISTRY, CocotbRunner, run_in_process_group

# Directory layout
TESTS_DIR = Path(__file__).parent.resolve()
REPO_ROOT = TESTS_DIR.parent
ARCH_TEST_APP_DIR = REPO_ROOT / "sw" / "apps" / "arch_test"
sys.path.insert(0, str(ARCH_TEST_APP_DIR.parent))
try:
    from arch_test import arch_sources, target_reference
finally:
    sys.path.pop(0)
ARCH_TEST_DIR = ARCH_TEST_APP_DIR / "riscv-arch-test"
REFERENCES_DIR = ARCH_TEST_APP_DIR / "references"

SUITE_ROOT = ARCH_TEST_DIR / "riscv-test-suite"
# The bench writes each test's signature here (run_simulation).
SIGNATURE_FILE = TESTS_DIR / "arch_signature.txt"

# rv32i_m holds F and D tests shared with RV64; rv64i_m holds RV64-only
# tests. Select only RVTEST_ISA strings naming RV64 and .S files directly in
# src/ for F and D. The nested sets have a dedicated b15 selector. Keep aligned with
# EXTENSION_SUITES in sw/apps/arch_test/generate_references.py.
DEFAULT_SUITES = ("rv64i_m",)
EXTENSION_SUITES: dict[str, tuple[str, ...]] = {
    "F": ("rv64i_m", "rv32i_m"),
    "D": ("rv64i_m", "rv32i_m"),
    "Zvk": ("rv32i_m",),
    # rv64i_m/Zfh holds the 64-bit integer conversions.
    "Zfh": ("rv64i_m", "rv32i_m"),
}

# The Zvk directory includes ShangMi as well as AES, SHA-2, GHASH and bit
# operations. The committed references require VECTOR=1 and VLEN=128. The
# opt-in DDR shards build a separate Spike reference per width. The default
# scalar matrix skips Zvk.
# Each test turns on mstatus.VS itself. VECTOR_ARCH replaces the Makefile's
# ARCH; keep it equal to FROST_VECTOR_MARCH in generate_references.py.
# All three e64 SHA files skip every group at this reference width. For
# SHA-512 and the advertised length use the separate vec_arch_test_v256
# cocotb entry and its vec_arch_test_v128 cross-register companion.
VECTOR_EXTENSIONS = {"Zvk"}
VECTOR_ARCH = "rv64imafdcv_zicsr_zifencei_zvbb_zvbc_zvkg_zvkned_zvknhb_zvkt"
RETIRE_TRACE = TESTS_DIR / "retire_trace.log"
ZVK_VLENS = (128, 256, 512)
ZVK_SHARDS = {
    "bits": (
        "vandn.vv-01.S",
        "vbrev8.v-01.S",
        "vclmul.vv-01.S",
        "vclmul.vx-01.S",
        "vclmulh.vv-01.S",
        "vclmulh.vx-01.S",
        "vrev8.v-01.S",
        "vrol.vv-01.S",
        "vror.vi-01.S",
        "vror.vv-01.S",
    ),
    "aes": (
        "vaesdf.vs-01.S",
        "vaesdf.vv-01.S",
        "vaesdm.vs-01.S",
        "vaesdm.vv-01.S",
        "vaesef.vs-01.S",
        "vaesef.vv-01.S",
        "vaesem.vs-01.S",
        "vaesem.vv-01.S",
    ),
    "keys": (
        "vaeskf1.vi-01.S",
        "vaeskf2.vi-01.S",
        "vaesz.vs-01.S",
        "vghsh.vv-01.S",
        "vgmul.vv-01.S",
    ),
    "sha": (
        "vsha2ch-e32.vv-01.S",
        "vsha2cl-e32.vv-01.S",
        "vsha2ms-e32.vv-01.S",
        "vsha2ch-e64.vv-01.S",
        "vsha2cl-e64.vv-01.S",
        "vsha2ms-e64.vv-01.S",
    ),
    "vx": ("vandn.vx-01.S", "vrol.vx-01.S", "vror.vx-01.S"),
}

# Only these corrected inputs lack 128-bit pins. A missing pin for any
# other file must still fail, even when a live Spike result is available.
ZVK_UNPINNED = {
    "vandn.vx-01.S",
    "vrol.vx-01.S",
    "vror.vx-01.S",
    "vsha2ch-e32.vv-01.S",
    "vsha2cl-e32.vv-01.S",
}

# The suite's extension directories that FROST runs.
DDR_ONLY = {"b15", "vm_sv39", "Zfa_H"}
TARGET_REFERENCES = {"vm_sv39", "Zfa_H", "Zcmop"}
SUPPORTED_EXTENSIONS = [
    "b15",
    "vm_sv39",
    "Zfa_H",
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
    # Zfa (F and D forms), and Zfh.
    "F_Zfa",
    "D_Zfa",
    "Zfh",
    "Zimop",
    "Zcmop",
]

# Extensions FROST implements only in part: extension -> test-name prefixes to
# run. Extensions not listed are not filtered here.
# K supplies Zbkb tests (pack/packh/packw/brev8; zip and unzip are RV32-only)
# and Zbkx tests (xperm4/xperm8). B supplies Zbc/Zbkc tests. AES, SHA, SM3, and
# SM4 are unsupported.
# privilege: All 21 RV64 sources at this pin match these prefixes. Keep
# future cases with new privilege or extension requirements under review.
# CMO supplies the Zicboz cbo.zero test.
EXTENSION_TEST_FILTERS: dict[str, set[str]] = {
    "K": {"pack", "packh", "packw", "brev8", "xperm4", "xperm8"},
    "privilege": {"ebreak", "ecall", "misalign"},
    "CMO": {"cbo.zero"},
    # Run all flat Zfh moves, memory, classification, sign, conversion
    # and square root programs. Other operations use the special-value
    # (b1) and rounding (b3) sets. Fused b1 programs are nested.
    "Zfh": {
        "flh",
        "fsh",
        "fmv.",
        "fclass",
        "fsgnj",
        "fcvt.",
        "fsqrt",
        *(f"f{op}_b1-" for op in ("min", "max", "eq", "lt", "le")),
        *(f"f{op}_b{n}-" for op in ("add", "sub", "mul", "div") for n in (1, 3)),
        *(f"f{op}_b3-" for op in ("madd", "msub", "nmadd", "nmsub")),
    },
}

# Tests excluded by filename prefix. The C directory's Zcb tests
# (clbu/clh/csb/cmul/...) run: FROST implements Zcb.
# Original Zvk inputs with pointer clobbers or e32 SHA overlap have no 128-bit
# reference. Only the counted shards admit their corrected copies. The five
# unsupported ShangMi files stay excluded in both modes.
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
# self-modifying Zifencei tests need icache or DDR. The three targeted DDR
# selections also require their data in DDR.
BRAM_UNSUPPORTED_EXTENSIONS = frozenset({"Zifencei", *DDR_ONLY})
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
    body: str = ""
    reference: str = ""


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


def discover_tests(
    extension: str, include_all: bool = False, *, counted_zvk: bool = False
) -> list[Path]:
    """Find the RV64 .S test files for an extension.

    The DDR samples use reviewed source lists. Other tests come from the
    extension's EXTENSION_SUITES directories. If the
    extension has a filter in EXTENSION_TEST_FILTERS, only tests whose
    filename (without numeric suffix) matches a filter prefix are returned.

    counted_zvk also admits the corrected VX and SHA cases without pins.
    Unless include_all is True, tests with more than SIM_MAX_TEST_CASES
    cases are left out as too slow to simulate.
    """
    if extension == "b15":
        return arch_sources.b15_sample(SUITE_ROOT)
    if extension == "Zfa_H":
        return [arch_sources.FLI_H]
    tests: list[Path] = []
    for suite in EXTENSION_SUITES.get(extension, DEFAULT_SUITES):
        src_dir = SUITE_ROOT / suite / extension / "src"
        if src_dir.is_dir():
            tests.extend(t for t in sorted(src_dir.glob("*.S")) if declares_rv64(t))
    if extension == "vm_sv39":
        return [t for t in tests if t.name in target_reference.VM_SOURCES]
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
            or (counted_zvk and extension == "Zvk" and t.name in ZVK_UNPINNED)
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


def shard_cost(source: Path) -> int:
    """Every source pays startup cost, including all 36 label-free Sv39 files."""
    return max(1, _count_test_cases(source))


def select_shard(tests: list[Path], shard: int, shard_count: int) -> list[Path]:
    """Return shard number `shard` (1-based) of `shard_count`, balanced by case count.

    Tests are dealt largest first to the shard with the fewest cases so far,
    so the shards take similar simulation time. The split depends only on the
    test list, so every CI job computes the same partition.
    """
    loads = [0] * shard_count
    members: list[list[Path]] = [[] for _ in range(shard_count)]
    sized = sorted(
        ((shard_cost(t), t) for t in tests),
        key=lambda item: (-item[0], str(item[1])),
    )
    for cases, test in sized:
        index = loads.index(min(loads))
        members[index].append(test)
        loads[index] += cases
    return sorted(members[shard - 1])


def get_reference_path(test_src: Path, mem_config: str = "bram") -> Path:
    """Return the reference signature path for a test source file.

    Spike references live under references/{suite}/{extension}/[subdir/]{test}.reference_output
    and come from generate_references.py, run with the image's pinned Spike. The
    suite name comes from the test's own path. In the ddr tier, the
    DDR_MISALIGNED_TESTS use their Sail reference under references_ddr/.
    """
    # Path shape: .../riscv-test-suite/{SUITE}/{EXT}/src/[{subdir}/]{test}.S
    rel = arch_sources.relative_source(test_src, SUITE_ROOT)
    if rel.parts[1] in TARGET_REFERENCES:
        return ARCH_TEST_APP_DIR / "target_reference.py"
    root = (
        DDR_REFERENCES_DIR
        if mem_config == "ddr" and rel.as_posix() in DDR_MISALIGNED_TESTS
        else REFERENCES_DIR
    )
    return root / arch_sources.reference_name(rel)


def compile_test(
    test_src: Path,
    mem_config: str = DEFAULT_MEM_CONFIG,
    extension: str = "",
    zvk_vlen: int | None = None,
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
    if extension == "vm_sv39":
        includes = "INCLUDES=-I. -Isv39"
        if test_src.name.startswith("vm_misaligned_"):
            includes += " -DFROST_MISALIGNED_SUPERPAGE"
        arch.append(includes)
    if zvk_vlen is not None:
        arch.append(f"ZVK_VLEN={zvk_vlen}")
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


def simulation_rvy_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Report whether the selected Verilator build defines FROST_RVY."""
    effective = os.environ if env is None else env
    resolved = resolve_rvy_args(
        effective.get("FROST_VERILATOR_EXTRA_ARGS", ""), effective
    )
    return rvy_enabled(resolved)


def run_simulation(
    coverage_label: str = "arch_test",
    vector_half: bool = False,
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
        verilator_extra_args=suite_guard.X3_VECTOR_ARGS if vector_half else (),
    )
    runner.coverage_label = coverage_label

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


def initial_signature(elf: Path) -> list[str]:
    """Read the linked initial data, before either the test or its trap handler ran."""
    symbols = elf_symbols(elf)
    start, end = symbols["begin_signature"], symbols["end_signature"]
    objdump = os.environ.get("RISCV_PREFIX", "riscv64-linux-") + "objdump"
    output = subprocess.run(
        [objdump, "-s", f"--start-address={start}", f"--stop-address={end}", str(elf)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    words = []
    for line in output.splitlines():
        fields = line.split()
        if fields and re.fullmatch("[0-9a-f]+", fields[0]):
            for word in fields[1:5]:
                if re.fullmatch("[0-9a-f]{8}", word):
                    words.append(bytes.fromhex(word)[::-1].hex())
    if len(words) * 4 != end - start:
        raise ValueError("Could not recover the complete linked signature")
    return words


def _reference_generator() -> ModuleType:
    """Load the reference builder for both the live checks and inventory tests."""
    path = ARCH_TEST_APP_DIR / "generate_references.py"
    spec = importlib.util.spec_from_file_location("generate_references", path)
    assert spec is not None and spec.loader is not None
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    return generator


def check_zvk_retirements(
    test_src: Path, vlen: int, disassembly: str, trace: str
) -> int:
    """Require exactly one retirement of each active operation, in source order."""
    # The retire log contains PCs but no opcodes. Match the instruction in
    # each TEST_CASE macro to its own DDR PC, excluding setup and stores.
    # SHA file names include SEW, but the mnemonic in the ELF does not.
    op = re.sub(r"-e(32|64)", "", test_src.name.removesuffix("-01.S"))
    groups = re.findall(
        r"^TEST_CASE_\w+\((\d+),\s*(\d+),\s*VINST,", test_src.read_text(), re.M
    )
    grouped = test_src.name in ZVK_SHARDS["sha"] + ZVK_SHARDS["keys"]
    e64 = grouped and "-e64" in test_src.name
    if grouped:
        # The first seven sites request one through seven four-element
        # groups. Ten more sites each process one group.
        avls = list(range(4, 29, 4)) + [4] * 10
        layout = [(str(avl), "64" if e64 else "32") for avl in avls]
        if groups != layout:
            raise ValueError(
                f"Unexpected four-element group layout for {test_src.name}"
            )
    if grouped or test_src.name in ZVK_SHARDS["vx"]:
        # SHA-256 and SHA-512 share opcodes. Check the actual SEW and AVL
        # in the compiled test, including the sites skipped by the VLEN gate.
        setups = re.findall(r"\bvsetivli\s+zero,(\d+),e(\d+),m1,", disassembly)
        if setups != groups:
            raise ValueError(f"Unexpected vector configuration for {test_src.name}")
    pcs = [
        int(pc, 16)
        for pc in re.findall(
            rf"^\s*([0-9a-f]+):\s+\w+\s+{re.escape(op)}\s", disassembly, re.M
        )
    ]
    if len(pcs) != len(groups) or not all(pc >= 0x80000000 for pc in pcs):
        raise ValueError(f"Expected {len(groups)} DDR sites for {op}, found {pcs}")
    # The pinned LMUL=1 macros jump over groups larger than vlenb bytes.
    expected = [
        pc
        for pc, (avl, sew) in zip(pcs, groups, strict=True)
        if 0 < int(avl) * int(sew) <= vlen
    ]
    if not expected and not (e64 and vlen == 128):
        raise ValueError(f"No active {op} groups at VLEN {vlen}")

    # Several tests run the same groups at 256 and 512. Check the width
    # measured in crt0 even if the expected signatures happen to agree.
    marker = re.search(r"^([0-9a-f]+) <frost_zvk_vlen>:", disassembly, re.M)
    if not marker or not trace:
        raise ValueError("Missing Zvk startup marker or retirement trace")
    widths = re.findall(rf"\bpc={marker[1]} rd=x5 val=([0-9a-f]+)", trace)
    if [int(w, 16) for w in widths] != [vlen]:
        raise ValueError(f"Expected VLEN {vlen}, traced {widths}")
    sites = set(pcs)
    retired = [int(pc, 16) for pc in re.findall(r"\bpc=([0-9a-f]+)", trace)]
    actual = [pc for pc in retired if pc in sites]
    if actual != expected:
        raise ValueError(
            f"{op} retired {len(actual)}/{len(expected)} active groups, "
            f"got {list(map(hex, actual))}, expected {list(map(hex, expected))}"
        )
    return len(actual)


def check_zvk_blocks(
    vlen: int, retired: int, signature: list[str], sew: int = 32
) -> int:
    """Check the live four-element groups independently of the PC decoder."""
    # .fill 256,8,0xdeadbeefdeadbeef zero-extends its low word in GNU as.
    # Skip the two-word canary at each end. Skipped sites still reserve space.
    fill = ("deadbeef",) * 4 if sew == 32 else ("deadbeef", "00000000") * 4
    if len(signature) != 64 * len(fill) + 4:
        raise ValueError(f"Unexpected e{sew} signature length {len(signature)}")
    # For a capacity of N groups the first N instructions write 1..N
    # groups. The final ten single-group cases start at block 28.
    instructions, first_blocks = {0: (0, 0), 1: (11, 1), 2: (12, 3), 4: (14, 10)}[
        vlen // (4 * sew)
    ]
    expected = [*range(first_blocks), *range(28, 38)] if instructions else []
    if retired != instructions:
        raise ValueError(f"Expected {instructions} e{sew} retirements, got {retired}")
    active = [
        i
        for i, block in enumerate(batched(signature[2:-2], len(fill)))
        if block != fill
    ]
    if active != expected:
        raise ValueError(f"Expected e{sew} blocks {expected}, got {active}")
    return len(active)


def run_single_test(
    test_src: Path,
    extension: str,
    mem_config: str = DEFAULT_MEM_CONFIG,
    *,
    reference: Path | None = None,
    zvk_vlen: int | None = None,
) -> TestResult:
    """Build, simulate, and verify a single arch test in the given mem config."""
    if zvk_vlen is not None:
        # Counted shards reconcile by filename, including the local overlap control.
        test_name = test_src.stem
    elif test_src.is_relative_to(SUITE_ROOT) or test_src.is_relative_to(
        ARCH_TEST_APP_DIR
    ):
        test_name = arch_sources.relative_source(test_src, SUITE_ROOT).as_posix()
    else:
        test_name = test_src.name
    if extension in DDR_ONLY and mem_config != "ddr":
        return TestResult(test_name, extension, "SKIP", "DDR-only architecture sample")
    if extension == "vm_sv39" and test_src.name not in target_reference.VM_SOURCES:
        return TestResult(test_name, extension, "FAIL", "No reviewed Sv39 oracle")
    if extension == "Zcmop" and test_src.name not in target_reference.ZCMOP_SOURCES:
        return TestResult(test_name, extension, "FAIL", "No reviewed Zcmop oracle")

    ref_path = reference or get_reference_path(test_src, mem_config)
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

    compiled, compile_out = compile_test(test_src, mem_config, extension, zvk_vlen)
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
        print(compile_out, flush=True)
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

    if extension in TARGET_REFERENCES:
        symbols = elf_symbols(ARCH_TEST_APP_DIR / "sw.elf")
        if extension == "vm_sv39":
            expected_sig = target_reference.vm_signature(
                test_src.name,
                symbols,
                ARCH_TEST_APP_DIR / "sw.S",
                rvy=simulation_rvy_enabled(),
            )
        elif extension == "Zcmop":
            expected_sig = target_reference.zcmop_signature(
                test_src.name, symbols, ARCH_TEST_APP_DIR / "sw.S"
            )
        else:
            expected_sig = target_reference.fli_h_signature(symbols)
    else:
        expected_sig = load_reference(ref_path)
    if not expected_sig:
        return TestResult(test_name, extension, "FAIL", "Empty reference")
    report = TESTS_DIR / os.environ.get("COCOTB_RESULTS_FILE", "results.xml")
    if zvk_vlen is not None:
        report.unlink(missing_ok=True)
    label = test_name.replace("/", "_")
    result = run_simulation(
        coverage_label=f"arch_{extension}_{label}", vector_half=extension == "Zfa_H"
    )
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

    if "<<PASS>>" not in combined_output or "<<FAIL>>" in combined_output:
        return TestResult(test_name, extension, "FAIL", "No <<PASS>> marker in output")

    if zvk_vlen is not None:
        try:
            cases = ElementTree.parse(report).findall(".//testcase")
        except (OSError, ElementTree.ParseError) as exc:
            return TestResult(
                test_name, extension, "FAIL", f"Invalid cocotb report: {exc}"
            )
        if (
            len(cases) != 1
            or cases[0].get("name") != "test_real_program"
            or any(
                cases[0].find(tag) is not None
                for tag in ("skipped", "failure", "error")
            )
        ):
            return TestResult(
                test_name, extension, "FAIL", "Expected one passing cocotb case"
            )

    actual_signatures = read_signatures(SIGNATURE_FILE)
    if not actual_signatures:
        return TestResult(test_name, extension, "FAIL", "The bench read no signature")

    if zvk_vlen is not None and len(actual_signatures) != 1:
        return TestResult(test_name, extension, "FAIL", "Expected one Zvk signature")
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
    if zvk_vlen is not None:
        # Counted Zvk cases check retirements separately, including the
        # VLEN 128 SHA-512 controls that intentionally leave the fill intact.
        return TestResult(test_name, extension, "PASS")
    initial = initial_signature(ARCH_TEST_APP_DIR / "sw.elf")
    if len(initial) != len(expected_sig):
        return TestResult(
            test_name, extension, "FAIL", "Linked signature length mismatch"
        )
    changed = sum(a != b for a, b in zip(actual_signatures[0], initial, strict=True))
    if not changed:
        return TestResult(test_name, extension, "FAIL", "Body left signature unchanged")
    return TestResult(
        test_name, extension, "PASS", body=f"changed={changed}/{len(initial)}"
    )


def run_named_tests(names: tuple[str, ...], mem_config: str) -> int:
    """Run explicit paths without discovery filters and require a pass for each."""
    passed = []
    for name in names:
        parts = Path(name).parts
        src = (
            ARCH_TEST_APP_DIR if parts and parts[0] == "local" else SUITE_ROOT
        ) / name
        if not src.is_file():
            print(f"Error: Test file not found: {name}")
            return 1
        if not declares_rv64(src):
            print(f"Error: {name} does not list RV64 in its RVTEST_ISA")
            return 1

        ext = parts[1] if len(parts) > 1 else "unknown"
        if len(parts) > 4 and parts[3].endswith("_b15"):
            ext = "b15"
        print(
            f"=== RISC-V Architecture Test: {name} (mem-config={mem_config}) ===",
            flush=True,
        )
        start = monotonic()
        result = run_single_test(src, ext, mem_config)
        _print_result(result)
        if len(names) > 1:
            print(f"  {name} took {monotonic() - start:.1f}s", flush=True)
        if result.status == "PASS" and (result.extension, result.test_name) == (
            ext,
            arch_sources.relative_source(src, SUITE_ROOT).as_posix(),
        ):
            passed.append(name)

    error = suite_guard.required_passes("riscv-arch-test", names, passed)
    if error:
        print(error)
        return 1
    return 0


def run_zvk_case(test_src: Path, vlen: int) -> TestResult:
    """Run one DDR case against a fresh width-matched Spike signature."""
    generator = _reference_generator()
    pinned = get_reference_path(test_src)
    with TemporaryDirectory() as tmp:
        _, status, detail = generator.generate_one_reference(
            test_src, generator.spike_env(), zvk_vlen=vlen, output_dir=Path(tmp)
        )
        if status != "OK":
            return TestResult(test_src.stem, "Zvk", "FAIL", f"Spike {status}: {detail}")
        reference = Path(tmp) / pinned.name
        if vlen == 128 and test_src.name not in ZVK_UNPINNED:
            match, diff = compare_signatures(
                load_reference(reference), load_reference(pinned)
            )
            if not match:
                return TestResult(
                    test_src.stem, "Zvk", "FAIL", f"Spike disagrees with pin:\n{diff}"
                )
            reference = pinned

        RETIRE_TRACE.unlink(missing_ok=True)
        result = run_single_test(
            test_src, "Zvk", "ddr", reference=reference, zvk_vlen=vlen
        )
        if result.status != "PASS":
            return result
        try:
            count = check_zvk_retirements(
                test_src,
                vlen,
                (ARCH_TEST_APP_DIR / "sw.S").read_text(),
                RETIRE_TRACE.read_text(),
            )
            activity = f"{count} active groups retired"
            if test_src.name in ZVK_SHARDS["aes"]:
                # run_single_test already required exact equality to this signature.
                blocks = check_zvk_blocks(vlen, count, load_reference(reference))
                activity = f"{count} instructions retired, {blocks} AES blocks"
            elif test_src.name in ZVK_SHARDS["keys"] + ZVK_SHARDS["sha"]:
                sew = 64 if "-e64" in test_src.name else 32
                blocks = check_zvk_blocks(vlen, count, load_reference(reference), sew)
                activity = (
                    f"{count} instructions retired, {blocks} four-element e{sew} groups"
                    if blocks
                    else "SHA-512 fill control, 0 instructions retired"
                )
            elif test_src.name in ZVK_SHARDS["vx"]:
                expected = {128: 21, 256: 25, 512: 28}[vlen]
                if count != expected:
                    raise ValueError(f"Expected {expected} VX retirements, got {count}")
        except (OSError, ValueError) as exc:
            return TestResult(test_src.stem, "Zvk", "FAIL", str(exc))
        result.message = f"{activity}, {detail} matched"
        return result


def run_sha_overlap_control(vlen: int) -> TestResult:
    """Require a precise illegal instruction trap at each original overlap."""
    # Each record holds mcause, mepc minus the expected fault PC, mtval
    # (the instruction encoding), and (vtype << 8) | vl for m1, ta, ma.
    ch, cl, ms = 0xBB182877, 0xBF182877, 0xB7182877
    cases = [(ch, 0xD004), (cl, 0xD004)]
    if vlen >= 256:
        cases.extend((op, 0xD804) for op in (ch, cl, ms))
    with TemporaryDirectory() as tmp:
        reference = Path(tmp) / "overlap.reference_output"
        reference.write_text(
            "".join(
                f"00000002\n00000000\n{op:08x}\n{config:08x}\n" for op, config in cases
            )
        )
        result = run_single_test(
            ARCH_TEST_APP_DIR / "zvk_sha_overlap.S",
            "Zvk",
            "ddr",
            reference=reference,
            zvk_vlen=vlen,
        )
        if result.status == "PASS":
            result.message = f"{len(cases)} precise illegal-instruction traps"
        return result


def run_zvk_shard(shard: str, vlen: int) -> int:
    """Run exactly the selected DDR files and fail on any missing or skipped case."""
    names = ZVK_SHARDS[shard]
    sources = {p.name: p for p in discover_tests("Zvk", counted_zvk=True)}
    if not names or len(set(names)) != len(names) or not set(names) <= sources.keys():
        raise ValueError(f"Empty, duplicate or unavailable Zvk selection: {names}")
    os.environ["FROST_VERILATOR_EXTRA_ARGS"] = " ".join(
        ("-GVECTOR=1", f"-GVLEN={vlen}", *suite_guard.BASE_RVV_ARGS)
    )
    os.environ["FROST_RETIRE_TRACE"] = "1"
    print(f"Zvk {shard}, DDR, VECTOR=1, VLEN={vlen}, {len(names)} cases", flush=True)
    passed = []
    for name in names:
        start = monotonic()
        result = run_zvk_case(sources[name], vlen)
        print(
            f"{name} VLEN={vlen} {result.status} {monotonic() - start:.2f}s "
            f"{result.message}",
            flush=True,
        )
        if result.status == "PASS":
            passed.append(result.test_name + ".S")
    print(f"Zvk {shard} VLEN={vlen}: {len(passed)}/{len(names)} passed")
    if shard == "sha":
        start = monotonic()
        control = run_sha_overlap_control(vlen)
        print(
            f"{control.test_name}.S VLEN={vlen} {control.status} "
            f"{monotonic() - start:.2f}s {control.message}",
            flush=True,
        )
        if control.status != "PASS":
            return 1
    return int(passed != list(names))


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

    suites = ", ".join(
        sorted(
            {
                arch_sources.relative_source(t, SUITE_ROOT).parts[0]
                for t in tests
                if t.is_relative_to(SUITE_ROOT) or t.is_relative_to(ARCH_TEST_APP_DIR)
            }
        )
    )
    shard_text = f", shard {shard[0]}/{shard[1]}" if shard is not None else ""
    print(
        f"\nExtension: {extension} ({len(tests)} tests{shard_text}, "
        f"suites={suites}, mem-config={mem_config})"
    )

    results = []

    for test_src in tests:
        result = run_single_test(test_src, extension, mem_config)
        reference = get_reference_path(test_src, mem_config)
        if reference.is_file() and reference.is_relative_to(ARCH_TEST_APP_DIR):
            result.reference = suite_guard.reference_id(reference)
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
    line = f"  {result.test_name:40s} {status_str} {result.body}"
    if result.message and result.status != "PASS":
        first_line = result.message.split("\n")[0]
        line += f"  ({first_line})"
    print(line)


# =============================================================================
# Pytest Integration
# =============================================================================


def test_privilege_state_selection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Select the companion on the full X3 DUT, keeping the default app intact."""
    monkeypatch.syspath_prepend(str(REPO_ROOT / "verif"))
    import rva23
    from cocotb_tests import priv_state
    from test_software_debug_profiles import scratch_app

    config = rva23.load_json(REPO_ROOT / rva23.TEST_CONFIG)
    case = config["privilege_state_companion"]
    assert case["test"] == "rva23_priv_test"
    assert case["environment"]["FROST_PRIV_STATE"] == "1"
    assert case["source"] == "sw/apps/rva23_priv_test/priv_state.c"
    assert REPO_ROOT / case["checker"] == Path(priv_state.__file__)
    manifest = rva23.load_json(REPO_ROOT / rva23.MANIFEST)
    assert sorted(priv_state.X3_ARGS) == sorted(rva23.simulator_args(manifest))
    entries = {entry["name"]: entry for entry in manifest["extensions"]}
    for name in case["body_counts"]:
        assert name not in SUPPORTED_EXTENSIONS
        assert entries[name]["status"] == "implemented"
        assert {case["source"], case["checker"]} <= set(
            entries[name]["tests"]["existing"]
        )

    for key, value in case["environment"].items():
        monkeypatch.setenv(key, value)
    runner = CocotbRunner.for_test(case["test"])
    try:
        assert runner.hdl_toplevel_module == "frost"
        assert runner.python_test_module == "cocotb_tests.test_real_program"
        env = runner.setup_environment()
        priv_state.check_profile(runner.app_name, env)
        with pytest.raises(AssertionError, match="VLEN"):
            priv_state.check_profile(
                runner.app_name,
                dict(
                    env,
                    FROST_VERILATOR_EXTRA_ARGS=env["FROST_VERILATOR_EXTRA_ARGS"]
                    + " -GVLEN=128",
                ),
            )
        with pytest.raises(AssertionError):
            priv_state.check_profile(
                runner.app_name, dict(env, FROST_COCOTB_MEM_CONFIG="bram")
            )
    finally:
        runner.restore_environment()

    # Reuse the same scratch directory to catch a stale image when returning
    # from the opt-in build to the ordinary CI program.
    app = scratch_app(tmp_path, case["test"])
    for enabled in (True, False):
        if not enabled:
            monkeypatch.delenv("FROST_PRIV_STATE")
        subprocess.run(
            ["make", "-s", "MEM_CONFIG=ddr", "sw.elf"],
            cwd=app,
            check=True,
            timeout=120,
        )
        symbols = elf_symbols(app / "sw.elf")
        assert symbols["main"] >= 0x8000_0000
        assert ("__wrap_main" in symbols) == enabled


def test_privilege_state_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    """Require every body and reject plausible substitutions in each extension."""
    monkeypatch.syspath_prepend(str(REPO_ROOT / "verif"))
    import rva23
    from cocotb_tests import priv_state

    config = rva23.load_json(REPO_ROOT / rva23.TEST_CONFIG)
    counts = config["privilege_state_companion"]["body_counts"]
    assert counts == {
        "Smstateen": 61,
        "Ssstateen": 40,
        "Smaia": 10,
        "Ssaia": 10,
        "Svbare": 2,
    }
    # Serialize a complete fixture in the same low-word-first order as the
    # real-program bench. This exercises the checker without any submodules.
    words = [priv_state.DWORDS, 0]
    offsets = {}
    for extension, body, fields in priv_state.records(rvy=False):
        for field, value in fields.items():
            offsets[extension, body, field] = len(words)
            words.extend((value & 0xFFFF_FFFF, value >> 32))
    assert priv_state.check_signature(words, rvy=False) == counts
    for incomplete in ([], words[:-2], [0, *words[1:]], [*words, 0, 0]):
        with pytest.raises(AssertionError):
            priv_state.check_signature(incomplete, rvy=False)

    for name, body, field, wrong in (
        ("Smstateen", "S off senvcfg", "scause", 9),
        ("Smstateen", "S revoked stopei", "post", 0),
        ("Smstateen", "S CSRIND+IMSIC sireg EIE", "traps", 1),
        ("Ssstateen", "SE1 S sstateen1", "mstateen", 0),
        ("Ssstateen", "U sstateen3", "scause", 0),
        ("Ssstateen", "all S sstateen0", "sstateen", 1),
        ("Smaia", "equal threshold", "topei", 0x50005),
        ("Smaia", "local mask", "traps", 1),
        ("Smaia", "first claim", "claim", 0x290029),
        ("Smaia", "second claim", "cause", 11),
        ("Ssaia", "global mask", "traps", 1),
        ("Ssaia", "first claim", "cause", (1 << 63) | 11),
        ("Ssaia", "second claim", "claim", 0x70007),
        ("Ssaia", "software clear", "eip", 1 << 53),
        ("Svbare", "transition 0", "Bare load", 0x55550000),
        ("Svbare", "transition 1", "Bare fetch", 0x52),
        ("Svbare", "transition 1", "other frame", 0xAAAA0001),
    ):
        index = offsets[name, body, field]
        corrupted = words.copy()
        corrupted[index : index + 2] = [wrong & 0xFFFF_FFFF, wrong >> 32]
        with pytest.raises(AssertionError, match=re.escape(f"{name} {body} {field}")):
            priv_state.check_signature(corrupted, rvy=False)

    # RVY adds writable TIDC bit 3 to mstateen0 and sstateen0 while preserving
    # gated-zero reads once mstateen0.TIDC is cleared.
    rvy_words = [priv_state.DWORDS, 0]
    rvy_offsets = {}
    for extension, body, fields in priv_state.records(rvy=True):
        for field, value in fields.items():
            rvy_offsets[extension, body, field] = len(rvy_words)
            rvy_words.extend((value & 0xFFFF_FFFF, value >> 32))
    assert priv_state.check_signature(rvy_words, rvy=True) == counts
    assert priv_state.TIDC == 0x8
    assert priv_state.check_signature(rvy_words if priv_state.RVY else words) == counts
    assert rvy_words != words
    with pytest.raises(AssertionError, match="Smstateen S all senvcfg mstateen0"):
        priv_state.check_signature(words, rvy=True)
    for name, body, field, wrong in (
        ("Smstateen", "S all senvcfg", "mstateen0", priv_state.MSTATEEN0_BASE),
        ("Ssstateen", "all S sstateen0", "sstateen", 0),
        ("Ssstateen", "U sstateen0", "sstateen", 0),
        ("Ssstateen", "revoked S sstateen0", "sstateen", priv_state.TIDC),
    ):
        index = rvy_offsets[name, body, field]
        corrupted = rvy_words.copy()
        corrupted[index : index + 2] = [wrong & 0xFFFF_FFFF, wrong >> 32]
        with pytest.raises(AssertionError, match=re.escape(f"{name} {body} {field}")):
            priv_state.check_signature(corrupted, rvy=True)

    # Verify config.RVY and priv_state's default check_signature path recognize
    # chained +define+, -D and --D spellings and respect last-definition-wins.
    import config as verif_config
    import importlib

    saved_extra = os.environ.get("FROST_VERILATOR_EXTRA_ARGS")
    try:
        for extra_args, expected_rvy in (
            ("", False),
            ("+define+X=1+FROST_RVY=1+FROST_RVY_HYBRID=1", True),
            ("--DFROST_RVY=1 --DFROST_RVY_HYBRID=1", True),
        ):
            monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", extra_args)
            importlib.reload(verif_config)
            importlib.reload(priv_state)
            assert verif_config.RVY is expected_rvy
            assert priv_state.RVY is expected_rvy
            expected_words = rvy_words if expected_rvy else words
            assert priv_state.check_signature(expected_words) == counts
    finally:
        if saved_extra is None:
            monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
        else:
            monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", saved_extra)
        importlib.reload(verif_config)
        importlib.reload(priv_state)


def test_vm_signature_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bind both DDR entries and their nonempty cases to the X3 target."""
    import importlib
    from collections import Counter

    from test_run_cocotb import TEST_REGISTRY

    monkeypatch.syspath_prepend(str(REPO_ROOT / "verif"))
    target = importlib.import_module("rva23")
    oracle = importlib.import_module("cocotb_tests.vm_signature")
    manifest = target.load_json(REPO_ROOT / target.MANIFEST)
    selection = target.load_json(REPO_ROOT / target.TEST_CONFIG)["vm_signature_tests"]
    assert selection["tier"] == "ddr"
    assert oracle.__file__ is not None
    assert REPO_ROOT / selection["oracle"] == Path(oracle.__file__)
    inventory = {item["name"]: item for item in manifest["extensions"]}
    programs = selection["programs"]
    assert [item["test"] for item in programs] == ["rv64ssvnapot_ddr", "vm_retry_test"]
    counts: Counter[str] = Counter()
    for item in programs:
        config = TEST_REGISTRY[item["test"]]
        env = dict(config.extra_env)
        assert config.hdl_toplevel_module == "frost"
        assert config.python_test_module == "cocotb_tests.test_real_program"
        # The VM tests also select the X3 cache size, outside the ISA profile.
        args = list(config.verilator_extra_args)
        assert args.count("-GL1I_CACHE_BYTES=65536") == 1
        args.remove("-GL1I_CACHE_BYTES=65536")
        assert args == [*target.simulator_args(manifest), "--assert"]
        assert env["FROST_COCOTB_MEM_CONFIG"] == selection["tier"]
        assert env["FROST_VM_SIGNATURE"] == item["signature"]
        assert (REPO_ROOT / item["source"]).parent == REPO_ROOT / "sw/apps" / str(
            config.app_name
        )
        cases = oracle.expected(item["signature"])
        assert all(cases.values())
        bodies = Counter(
            name.split()[0] for name in cases if not name.startswith("Profile ")
        )
        assert dict(bodies) == item["bodies"]
        counts.update(bodies)
        for extension in bodies:
            assert inventory[extension]["status"] == "implemented"
            existing = inventory[extension]["tests"]["existing"]
            assert item["source"] in existing and selection["oracle"] in existing
    assert dict(counts) == {
        "Svnapot": 2,
        "Svade": 10,
        "Ssccptr": 3,
        "Svinval": 8,
        "Svvptc": 3,
        "Svpbmt": 6,
        "Ssnpm": 3,
        "Supm": 4,
    }


def test_vm_companion_bodies(tmp_path: Path) -> None:
    """Count lower-mode launches and check the actual fence and mask encodings."""
    import shutil

    if not shutil.which("riscv64-linux-as"):
        pytest.skip("requires the image's RISC-V toolchain")
    app = tmp_path / "apps/vm_retry_test"
    app.mkdir(parents=True)
    for name in ("Makefile", "main.S"):
        shutil.copyfile(REPO_ROOT / "sw/apps/vm_retry_test" / name, app / name)
    shutil.copytree(REPO_ROOT / "sw/common", tmp_path / "common")
    subprocess.run(["make", "MEM_CONFIG=ddr", "sw.S"], cwd=app, check=True)
    code = (app / "sw.S").read_text()
    # Each mret in these straight-line regions starts one S or U body.
    # The shared trap return and the MPRV accesses lie outside this count.
    starts = {
        "svade": 20,
        "ssccptr": 3,
        "svinval": 8,
        "svvptc": 6,
        "svpbmt": 19,
        "ssnpm": 21,
        "supm": 8,
    }
    sections = {}
    for name, end in zip(starts, [*list(starts)[1:], "set_pmm"], strict=True):
        part = code.split(f"<{name}>:")[1].split(f"<{end}>:")[0]
        assert part.count("\tmret") == starts[name], name
        sections[name] = part
    # No translation fence or satp change may accidentally publish V inside
    # the measured interval. Initial invalidations precede the first sample.
    samples = sections["svvptc"].split("mcycle")
    assert len(samples) == 7
    for window in samples[1::2]:
        assert "\tsd\t" in window and "\tmret" in window
        assert not re.search(r"sfence|sinval|satp", window)
    retry = code.split("<retry>:")[1].split("<trap>:")[0]
    assert "\tmret" in retry and not re.search(r"sfence|sinval|satp", retry)
    instructions = re.findall(r"^\s*[0-9a-f]+:\s+([0-9a-f]{8})\s", code, re.M)
    invalidations = [
        instructions[i + 1 : i + 3]
        for i, bits in enumerate(instructions)
        if bits == "18000073"
    ]
    assert invalidations == [
        [word, "18100073"] for word in ("16000073", "16a00073", "160c0073", "16ac0073")
    ]
    assert re.findall(r"\t(v\S+)\t[^\n]*v0\.t", code) == [
        "vlse64.v",
        "vsse64.v",
        "vloxei64.v",
        "vsoxei64.v",
    ]


@pytest.mark.parametrize("program", ["retry", "napot"])
def test_vm_signature_controls(monkeypatch: pytest.MonkeyPatch, program: str) -> None:
    """A missing body, a corrupted field or an out-of-bound retry must fail."""
    import importlib

    monkeypatch.syspath_prepend(str(REPO_ROOT / "verif"))
    oracle = importlib.import_module("cocotb_tests.vm_signature")
    cases = oracle.expected(program)
    words: list[int] = []
    bad = []
    for name, fields in cases.items():
        for label, value in fields:
            good = value.start if isinstance(value, range) else value
            wrong = value.stop if isinstance(value, range) else good ^ 1
            bad.append((len(words), wrong, name, label))
            words.extend((good & 0xFFFFFFFF, good >> 32))
    assert len(oracle.check(program, words)) == len(cases) > 0
    with pytest.raises(AssertionError, match="words"):
        oracle.check(program, words[2:])
    for index, wrong, name, label in bad:
        corrupt = words.copy()
        corrupt[index : index + 2] = [wrong & 0xFFFFFFFF, wrong >> 32]
        with pytest.raises(AssertionError, match=re.escape(f"{name} {label}")):
            oracle.check(program, corrupt)


def test_counter_trap_signatures(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise the FROST checker separately from the pinned ACT signatures."""
    import importlib
    import json

    verif = REPO_ROOT / "verif"
    monkeypatch.syspath_prepend(str(verif))
    checks = importlib.import_module("cocotb_tests.counter_traps")
    selection = json.loads((verif / "targets/rva23_non_h_tests.json").read_text())
    case = selection["counter_trap_companion"]
    target = json.loads((verif / "targets/rva23_non_h.json").read_text())
    evidence = {e["name"]: e["tests"]["existing"] for e in target["extensions"]}
    counts = {
        "Zihpm": 4,
        "Sscofpmf": 12,
        "Sscounterenw": (11 * 4 + 21) * 3,
        "Ss1p13": 14,
        "Sstvecd": 4,
        "Sstvala": 8,
        "Sstc": 8 * 2 * 2 + 2,
    }
    assert case["body_counts"] == counts
    assert set(case["expected_outcomes"]) == set(counts)
    for name in counts:
        assert name not in SUPPORTED_EXTENSIONS
        assert case["sources"][0] in evidence[name]
        assert case["checker"] in evidence[name]

    # Synthetic input checks the verifier. Only the DDR run supplies DUT data.
    pc = {name: 0x80001004 + 128 * i for i, name in enumerate(checks.SYMBOLS)}
    rows = checks.expectations(pc)
    assert len({(row.extension, row.name) for row in rows}) == sum(counts.values())
    base = pc["vectors"]
    assert [
        (row.fields["stvec"], row.fields["entry"])
        for row in rows
        if row.extension == "Sstvecd"
    ] == [(base, base)] * 2 + [(base | 1, base)] * 2
    assert [
        (row.fields["irq9_entry"], row.fields["irq5_entry"])
        for row in rows
        if "irq9_entry" in row.fields
    ] == [(base, base), (base + 36, base + 20)]
    words = [len(rows), 0, 1 << 21, 32]
    time = {
        "before": 100,
        "a0": 120,
        "after": 6000,
        "irq5_stimecmp": 5100,
        "irq5_time": 5200,
    }
    mutations = []
    for row in rows:
        for key, value in row.fields.items():
            mutations.append((len(words), row.extension, key))
            words.append(time[key] if value is None else value)
    words[1] = len(words) - 2

    def read(address: int, count: int) -> list[int]:
        assert address == 0x18000
        assert count == 2 * len(words)
        return [half for w in words for half in (w & 0xFFFFFFFF, w >> 32)]

    assert checks.verify(pc.get, read) == counts
    for invalid in ([], words[:-1], words + [0], [0] + words[1:]):
        with pytest.raises(AssertionError):
            checks.compare(rows, invalid)
    # Every fixed field must be checked. The high-bit perturbation also
    # moves a legal time read or lower bound outside its sampling interval.
    for index, extension, field in mutations:
        corrupted = words.copy()
        if field.endswith("entry"):
            corrupted[index] -= 4  # Adjacent slot, including rounded-down BASE.
        elif field.endswith("stvec"):
            corrupted[index] ^= 1  # Right BASE but wrong mode.
        elif extension == "Sstvala" and field == "stval":
            # Report the instruction start for a second-half fault, or
            # the next halfword for a first-half or data fault.
            corrupted[index] += -2 if words[index] == 0x40003000 else 2
        elif field == "irq5_time" and extension == "Ss1p13":
            corrupted[index] = time["irq5_stimecmp"] - 1
        else:
            corrupted[index] = 0 if field == "after" else words[index] ^ (1 << 63)
        with pytest.raises(AssertionError, match=extension):
            checks.compare(rows, corrupted)


def _zvk_inventory() -> set[str]:
    """Read the supported 128-bit inventory even on a checkout without ACT."""
    return {
        path.with_suffix(".S").name
        for path in (REFERENCES_DIR / "rv32i_m/Zvk").glob("*.reference_output")
        if not path.name.startswith(tuple(EXTENSION_TEST_EXCLUDES["Zvk"]))
    }


def _check_zvk_selection(rows: list[dict[str, Any]]) -> None:
    """Require one CI owner per counted source and width, including fill controls."""
    pins = _zvk_inventory()
    assert len(pins) == 27
    inventory = pins | ZVK_UNPINNED
    assert len(inventory) == 32
    expected = Counter((name, vlen) for name in inventory for vlen in (128, 256, 512))
    owners: Counter[tuple[str, int]] = Counter()
    for row in rows:
        if "zvk_vlen" in row or "zvk_shard" in row:
            assert row["mem_config"] == "ddr" and row["zvk_vlen"] in ZVK_VLENS
            owners.update(
                (name, row["zvk_vlen"])
                for shard in row["zvk_shard"].split()
                for name in ZVK_SHARDS[shard]
            )
    assert not expected - owners, f"missing Zvk cases: {expected - owners}"
    assert not owners - expected, f"extra Zvk cases: {owners - expected}"


def _arch_workflow() -> dict[Any, Any]:
    """Read the CI workflow including its manual inputs."""
    import yaml  # type: ignore[import-untyped]

    return yaml.safe_load((REPO_ROOT / ".github/workflows/ci.yml").read_text())


def test_zvk_ci_coverage() -> None:
    """The bounded manual DDR step dispatches exactly the reviewed Zvk union."""
    workflow = _arch_workflow()
    switch = workflow[True]["workflow_dispatch"]["inputs"]["arch_zvk"]
    assert switch["type"] == "boolean" and switch["default"] is False
    ((family, step),) = (
        (name, s)
        for name, job in workflow["jobs"].items()
        for s in job.get("steps", ())
        if "--zvk-shard" in s.get("run", "")
    )
    assert family == "test-arch-compliance"
    job = workflow["jobs"][family]
    assert (
        step["if"]
        == "github.event_name == 'workflow_dispatch' && inputs.arch_zvk && matrix.zvk_vlen"
    )
    assert 0 < step["timeout-minutes"] <= 45
    run = step["run"]
    assert "make -C tests clean &&" in run
    assert (
        "python3 tests/test_arch_compliance.py --zvk-shard ${{ matrix.zvk_shard }}"
        in run
    )
    assert "--vlen ${{ matrix.zvk_vlen }} --mem-config ${{ matrix.mem_config }}" in run
    _check_zvk_selection(job["strategy"]["matrix"]["include"])
    assert set(ZVK_SHARDS["aes"]) == {
        f"vaes{op}.{form}-01.S"
        for op in ("df", "dm", "ef", "em")
        for form in ("vs", "vv")
    }


@pytest.mark.parametrize("shard", ZVK_SHARDS)
@pytest.mark.parametrize("change", ["drop", "double"])
def test_zvk_selection_rejects_bad_roster(
    monkeypatch: pytest.MonkeyPatch, change: str, shard: str
) -> None:
    """A missing or duplicated case must fail the inventory check."""
    job = _arch_workflow()["jobs"]["test-arch-compliance"]
    rows = job["strategy"]["matrix"]["include"]
    _check_zvk_selection(rows)
    names = ZVK_SHARDS[shard]
    monkeypatch.setitem(
        ZVK_SHARDS, shard, names[1:] if change == "drop" else names + names[:1]
    )
    reason = "missing" if change == "drop" else "extra"
    with pytest.raises(
        AssertionError, match=rf"{reason} Zvk cases: .*{re.escape(names[0])}"
    ):
        _check_zvk_selection(rows)


def test_zvk_aes_activity() -> None:
    """The 128-bit pins cover eleven blocks and cannot stand in for wider runs."""
    for name in ZVK_SHARDS["aes"]:
        src = SUITE_ROOT / "rv32i_m/Zvk/src" / name
        signature = load_reference(get_reference_path(src))
        assert check_zvk_blocks(128, 11, signature) == 11
        with pytest.raises(ValueError, match="Expected 11 e32 retirements, got 10"):
            check_zvk_blocks(128, 10, signature)
        for vlen, retired in ((256, 12), (512, 14)):
            with pytest.raises(ValueError, match="Expected e32 blocks"):
                check_zvk_blocks(vlen, retired, signature)
        signature[2:6] = ["deadbeef"] * 4
        with pytest.raises(ValueError, match="Expected e32 blocks"):
            check_zvk_blocks(128, 11, signature)


def test_zvk_combined_dispatch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run every shard and reject any skipped file or overlap control."""
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "SUITE_ROOT", tmp_path)
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(
        sys,
        "argv",
        ["act", "--zvk-shard", *ZVK_SHARDS, "--vlen", "256", "--mem-config", "ddr"],
    )
    sources = tmp_path / "rv32i_m/Zvk/src"
    sources.mkdir(parents=True)
    names = [name for shard in ZVK_SHARDS.values() for name in shard]
    for name in names:
        (sources / name).write_text('RVTEST_ISA("RV64IV")\n')

    def run(source: Path, vlen: int) -> TestResult:
        assert vlen == 256 and os.environ["FROST_RETIRE_TRACE"] == "1"
        assert os.environ["FROST_VERILATOR_EXTRA_ARGS"] == " ".join(
            ("-GVECTOR=1", "-GVLEN=256", *suite_guard.BASE_RVV_ARGS)
        )
        seen.append(source.name)
        return TestResult(source.stem, "Zvk", "SKIP" if source.name == skip else "PASS")

    monkeypatch.setattr(module, "run_zvk_case", run)
    control = "zvk_sha_overlap.S"
    monkeypatch.setattr(
        module, "run_sha_overlap_control", lambda vlen: run(Path(control), vlen)
    )
    names.insert(names.index(ZVK_SHARDS["sha"][-1]) + 1, control)
    for skip in ("", names[0], *(shard[-1] for shard in ZVK_SHARDS.values()), control):
        seen: list[str] = []
        assert main() == int(bool(skip))
        assert seen == names


def test_zvk_group_controls() -> None:
    """A pin alone cannot establish activity, especially for SHA-512."""
    for name in ZVK_SHARDS["keys"] + ZVK_SHARDS["sha"]:
        if name in ZVK_UNPINNED:
            continue
        src = SUITE_ROOT / "rv32i_m/Zvk/src" / name
        signature = load_reference(get_reference_path(src))
        if "-e64" in name:
            assert check_zvk_blocks(128, 0, signature, 64) == 0
            for vlen, retired in ((256, 11), (512, 12)):
                with pytest.raises(ValueError, match="Expected e64 blocks"):
                    check_zvk_blocks(vlen, retired, signature, 64)
            signature[2] = "12345678"
            with pytest.raises(ValueError, match="Expected e64 blocks"):
                check_zvk_blocks(128, 0, signature, 64)
        else:
            assert check_zvk_blocks(128, 11, signature, 32) == 11
            signature[2:6] = ["deadbeef"] * 4
            with pytest.raises(ValueError, match="Expected e32 blocks"):
                check_zvk_blocks(128, 11, signature, 32)


def test_zvk_correction_guards(tmp_path: Path) -> None:
    """Never silently change the register patch if a source drifts."""
    generator = _reference_generator()
    src = tmp_path / "vandn.vx-01.S"
    original = "#define DATA_BASE x3\n#define VLENB_CACHE x5\n"
    src.write_text(original)
    assert generator.source_text(src, counted_zvk=False) == original
    assert generator.source_text(src, counted_zvk=True) == (
        "#define DATA_BASE x8\n#define VLENB_CACHE x10\n"
    )
    for changed in ("#define DATA_BASE x3\n", original * 2):
        src.write_text(changed)
        with pytest.raises(ValueError, match="expected exactly one"):
            generator.source_text(src, counted_zvk=True)

    src = tmp_path / "vsha2ch-e64.vv-01.S"
    src.write_text("TEST_CASE_WVV(4, 64, VINST, v16, 0*8, v17, 4*8, v16, 0*8)\n")
    legal = "TEST_CASE_WVV(4, 64, VINST, v18, 0*8, v17, 4*8, v16, 0*8)\n"
    assert generator.source_text(src, counted_zvk=True) == legal
    src.write_text(legal)
    with pytest.raises(ValueError, match="expected exactly one"):
        generator.source_text(src, counted_zvk=True)


def test_zvk_overlap_verdict(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Neither a missing trap nor a failed simulator satisfies the control."""
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "SIGNATURE_FILE", tmp_path / "signature")
    monkeypatch.setattr(module, "compile_test", lambda *_: (True, ""))
    report = tmp_path / "results.xml"
    monkeypatch.setenv("COCOTB_RESULTS_FILE", str(report))

    def simulate(**_: str) -> subprocess.CompletedProcess[str]:
        report.write_text('<testsuite><testcase name="test_real_program"/></testsuite>')
        SIGNATURE_FILE.write_text(" ".join(words))
        return subprocess.CompletedProcess(["make"], status, "<<PASS>>", "")

    monkeypatch.setattr(module, "run_simulation", simulate)
    status = 0
    words = [
        "00000002",
        "00000000",
        "bb182877",
        "0000d004",
        "00000002",
        "00000000",
        "bf182877",
        "0000d004",
    ]
    assert run_sha_overlap_control(128).status == "PASS"
    for i in range(len(words)):
        old = words[i]
        words[i] = "00000001"
        result = run_sha_overlap_control(128)
        assert result.status == "FAIL" and f"word {i}:" in result.message
        words[i] = old
    status = 2
    result = run_sha_overlap_control(128)
    assert result.status == "FAIL" and "Simulation error" in result.message


def test_zvk_verdict(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A good signature needs a fresh trace, and a good trace needs every word."""
    module = sys.modules[__name__]
    src = tmp_path / "vclmul.vv-01.S"
    src.write_text(
        "TEST_CASE_VVV(4, 64, VINST, v1, v2, 0, v3, 8)\n"
        "TEST_CASE_VVV(8, 64, VINST, v4, v5, 0, v6, 8)\n"
    )
    (tmp_path / "sw.S").write_text(
        "0000000000000052 <frost_zvk_vlen>:\n"
        "80000010:  3221a0d7  vclmul.vv v1,v2,v3\n"
        "80000030:  32532257  vclmul.vv v4,v5,v6\n"
    )
    pin = tmp_path / "vclmul.vv-01.reference_output"
    pin.write_text("deadbeef\n")
    monkeypatch.setattr(module, "ARCH_TEST_APP_DIR", tmp_path)
    monkeypatch.setattr(module, "RETIRE_TRACE", tmp_path / "retire_trace.log")
    monkeypatch.setattr(module, "SIGNATURE_FILE", tmp_path / "signature")
    report = tmp_path / "results.xml"
    monkeypatch.setenv("COCOTB_RESULTS_FILE", str(report))
    monkeypatch.setattr(module, "get_reference_path", lambda _: pin)
    monkeypatch.setattr(module, "compile_test", lambda *_: (True, ""))

    def generate(
        source: Path, env: Path, *, zvk_vlen: int, output_dir: Path
    ) -> tuple[str, str, str]:
        assert source == src and zvk_vlen == 256
        (output_dir / pin.name).write_text(expected + "\n")
        return source.stem, "OK", "1 word"

    generator = SimpleNamespace(
        spike_env=lambda: tmp_path, generate_one_reference=generate
    )
    monkeypatch.setattr(module, "_reference_generator", lambda: generator)

    def simulate(**_: str) -> subprocess.CompletedProcess[str]:
        if xml:
            report.write_text(xml)
        SIGNATURE_FILE.write_text("12345678\n")
        if trace:
            RETIRE_TRACE.write_text(trace)
        return subprocess.CompletedProcess(["make"], status, "<<PASS>>", "")

    monkeypatch.setattr(module, "run_simulation", simulate)
    status = 0
    expected = "12345678"
    width = "1 pc=0000000000000052 rd=x5 val=0000000000000100\n"
    trace = width + "2 pc=0000000080000010\n"
    xml = '<testsuite><testcase name="test_real_program"/></testsuite>'
    result = run_zvk_case(src, 256)
    assert (result.status, result.test_name) == ("PASS", src.stem)
    xml = '<testsuite><testcase name="test_real_program"><skipped/></testcase></testsuite>'
    result = run_zvk_case(src, 256)
    assert result.status == "FAIL" and "one passing cocotb case" in result.message
    xml = ""
    result = run_zvk_case(src, 256)
    assert result.status == "FAIL" and "Invalid cocotb report" in result.message
    xml = '<testsuite><testcase name="test_real_program"/></testsuite>'
    expected = "12345679"
    result = run_zvk_case(src, 256)
    assert (
        result.status == "FAIL"
        and "word 0: got 12345678, expected 12345679" in result.message
    )
    expected = "12345678"
    trace = width
    result = run_zvk_case(src, 256)
    assert result.status == "FAIL" and "retired 0/1 active groups" in result.message
    trace = ""
    result = run_zvk_case(src, 256)
    assert result.status == "FAIL" and "retire_trace.log" in result.message
    status = 2
    result = run_zvk_case(src, 256)
    assert result.status == "FAIL" and "Simulation error" in result.message


@pytest.mark.parametrize(
    "arguments",
    [("--extensions", "Zcmop"), ("--test", "rv64i_m/Zcmop/src/c.mop.1-01.S")],
)
def test_link_dependent_signature_has_no_spike_pin(
    arguments: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Reject both routes before the generator creates an unusable reference."""
    generator = _reference_generator()
    monkeypatch.setattr(sys, "argv", ["generate_references.py", *arguments])
    with pytest.raises(SystemExit) as error:
        generator.main()
    assert error.value.code == 2
    assert "target_reference.py" in capsys.readouterr().err


def test_optional_vector_suite_matches_references() -> None:
    """The vector crypto tests have references and a matching reference build.

    The default scalar matrix skips the vector directory, which includes ShangMi.
    """
    generator = _reference_generator()

    assert generator.discover_tests("b15") == discover_tests("b15")
    for path in discover_tests("b15"):
        assert generator.reference_path(path) == get_reference_path(path)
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
        if extension == "Zvk":
            assert Counter(t.name for t in tests) == Counter(_zvk_inventory())
            counted = discover_tests("Zvk", counted_zvk=True)
            assert Counter(t.name for t in counted) == Counter(
                _zvk_inventory() | ZVK_UNPINNED
            )
            corrected = {
                t.name
                for t in counted
                if generator.source_text(t, counted_zvk=True) != t.read_text()
            }
            assert corrected == ZVK_UNPINNED | {
                "vsha2ch-e64.vv-01.S",
                "vsha2cl-e64.vv-01.S",
                "vsha2ms-e64.vv-01.S",
            }
        missing = [t.name for t in tests if not get_reference_path(t).exists()]
        assert not missing, f"no Spike reference for {missing}"


def test_ddr_misaligned_references() -> None:
    """The DDR-tier misalign tests have Sail references that differ from Spike's."""
    generator = _reference_generator()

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


def check_source_inventory() -> None:
    """Audit the entire pinned discovery domain, including every exclusion."""
    cases = suite_guard.inventory(suite_guard.ACT)
    sources = set((SUITE_ROOT / "rv64i_m").glob("*/src/**/*.S"))
    sources.update(
        path
        for path in (SUITE_ROOT / "rv32i_m").glob("*/src/**/*.S")
        if declares_rv64(path)
    )
    sources.update((ARCH_TEST_APP_DIR / "local").glob("*/src/*.S"))
    assert {
        arch_sources.relative_source(p, SUITE_ROOT).as_posix() for p in sources
    } == {c.source for c in cases}
    nested = arch_sources.discover_b15(SUITE_ROOT)
    assert Counter(p.relative_to(SUITE_ROOT).parts[1] for p in nested) == {
        "F": 200,
        "D": 532,
    }
    assert len({get_reference_path(p) for p in nested}) == 732
    assert {p.relative_to(SUITE_ROOT).as_posix() for p in nested} == {
        c.source
        for c in cases
        if c.family == "b15" and not c.source.startswith("local/")
    }
    vm = sorted((SUITE_ROOT / "rv64i_m/vm_sv39/src").glob("*.S"))
    assert len(vm) == 36 and all(
        _count_test_cases(p) == 0 and shard_cost(p) > 0 for p in vm
    )
    shards = [select_shard(vm, i, 3) for i in (1, 2, 3)]
    assert [len(part) for part in shards] == [12, 12, 12]
    assert Counter(p for part in shards for p in part) == Counter(vm)
    assert Counter(
        c.outcome for c in cases if c.family == "vm_sv39" and c.tier == "ddr"
    ) == {
        "PASS": 34,
        "EXCLUDED": 2,
    }


def test_half_precision_operand_size(tmp_path: Path) -> None:
    """Use exactly one FLEN slot per half, even between wider operands."""
    src = tmp_path / "operands.S"
    src.write_text(
        "NAN_BOXED(0,16,FLEN)\n"
        "NAN_BOXED(32769,16,FLEN)\n"
        "NAN_BOXED(0x7f7fffff139095039,32,FLEN)\n"
        "NAN_BOXED(0x7fff,16,FLEN)\n"
        "NAN_BOXED(0,32,FLEN)\n"
        "NAN_BOXED(0,64,FLEN)\n"
    )
    prepare = _reference_generator().source_text
    prepared = prepare(src, counted_zvk=False)
    assert prepared == (
        "NAN_BOXED(0xffff0000,32,FLEN)\n"
        "NAN_BOXED(0xffff8001,32,FLEN)\n"
        "NAN_BOXED(0x7f7fffff,32,FLEN)\n"
        "NAN_BOXED(0xffff7fff,32,FLEN)\n"
        "NAN_BOXED(0,32,FLEN)\n"
        "NAN_BOXED(0,64,FLEN)\n"
    )
    src.write_text(prepared)
    assert prepare(src, counted_zvk=False) == prepared
    src.write_text("NAN_BOXED(65536,16,FLEN)\n")
    with pytest.raises(ValueError, match="16-bit"):
        prepare(src, counted_zvk=False)


@pytest.mark.parametrize(
    ("source", "results"),
    [
        # b1 starts with +0, -0, +2**-24 and -2**-24.
        ("fcvt.d.h_b1", (0, 1 << 63, 0x3E70000000000000, 0xBE70000000000000)),
        ("fclass_b1", (16, 8, 32, 4)),
        ("fcvt.w.h_b1", (0, 0)),
        # b22 begins with 0x3249 and 0x35b7, widened exactly to boxed singles.
        ("fcvt.s.h_b22", (0xFFFFFFFF3E492000, 0xFFFFFFFF3EB6E000)),
    ],
)
def test_boxed_half_results(source: str, results: tuple[int, ...]) -> None:
    """Catch bad input shared by Spike and RTL without needing the submodule."""
    path = REFERENCES_DIR / "rv32i_m/Zfh" / f"{source}-01.reference_output"
    words = [int(w, 16) for w in load_reference(path)]
    # Skip the 64-bit canary. Each result and its FCSR occupy two words each.
    for i, result in enumerate(results):
        start = 2 + 4 * i
        assert words[start : start + 4] == [result & 0xFFFFFFFF, result >> 32, 0, 0]


def test_reviewed_b15_references() -> None:
    """Verify the active FCSR records and the padding of the final short file."""
    sample = discover_tests("b15")
    assert len(sample) == 9
    flags: dict[str, set[int]] = {"F": set(), "D": set()}
    for path in sample:
        if path == arch_sources.ROUNDING:
            continue
        words = load_reference(get_reference_path(path))
        assert len(words) == 3076
        assert words[:2] == words[-2:] == ["e7d4b281", "6f5ca309"]
        count = 629 if path.name == "fnmsub.d_b15-133.S" else 768
        active = words[2 : 2 + 4 * count]
        assert words[2 + 4 * count : -2] == ["deadbeef"] * (4 * (768 - count))
        assert active[3::4] == ["00000000"] * count
        precision = path.relative_to(SUITE_ROOT).parts[1]
        if precision == "F":
            assert active[1::4] == ["ffffffff"] * count
        flags[precision].update(int(word, 16) for word in active[2::4])
        if path.is_file():
            assert _count_test_cases(path) == count and declares_rv64(path)
    assert flags == {"F": {0, 1, 5}, "D": {0, 1, 5}}


def test_directed_fused_rounding() -> None:
    """Review all 70 Spike pairs independently using exact binary endpoints."""
    expected: list[int] = []
    for width, frac in ((32, 23), (64, 52)):
        sign = 1 << (width - 1)
        inf = sign - (1 << frac)
        nan = inf + (1 << (frac - 1))
        one = (inf - (1 << frac)) // 2
        box = (1 << 64) - (1 << width)
        for case, flag in enumerate((1, 3, 5, 16, 0, 0, 0)):
            for mode in range(5):
                # Halfway above an even result rounds up only for RUP and RMM.
                increment = int(mode in (3, 4))
                bits = (
                    one + increment,
                    increment,
                    inf - int(mode in (1, 2)),
                    nan,
                    sign | inf,
                    nan,
                    sign,
                )[case]
                expected.extend((box | bits, (mode << 5) | flag))
    actual = load_reference(get_reference_path(arch_sources.ROUNDING))
    assert actual == target_reference.hex_words(expected)


def _check_fd_ddr_inventory(workflow: dict[Any, Any]) -> list[str]:
    """Check the opt-in step and its exact source union even without the submodule."""
    option = workflow[True]["workflow_dispatch"]["inputs"]["arch_ddr"]
    assert option["type"] == "boolean" and option["default"] is False
    job = workflow["jobs"]["test-arch-compliance"]
    (regular,) = (s for s in job["steps"] if "--extensions" in s.get("run", ""))
    assert regular["if"] == "steps.reuse.outputs.run != 'false'"
    assert "--no-sim-filter" not in regular["run"]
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
        "${{ matrix.timeout_minutes || "
        "(github.event_name == 'workflow_dispatch' && inputs.arch_ddr && matrix.fd_ddr_shard != '' && "
        "((inputs.arch_zvk && matrix.zvk_vlen && 360) || 315)) || "
        "(inputs.arch_zvk && matrix.zvk_vlen && 165) || 120 }}"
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
    workflow = _arch_workflow()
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
        assert (
            sum(len(src) for ext, src in files.items() if ext not in DDR_ONLY)
            == {"bram": 747, "ddr": 426}[mem_config]
        )
        if mem_config == "ddr":
            check_source_inventory()
            assert {ext: len(files[ext]) for ext in DDR_ONLY} == {
                "b15": 9,
                "vm_sv39": 34,
                "Zfa_H": 1,
            }
        suite_guard.check_pin(suite_guard.ACT, ARCH_TEST_DIR)
        for ext, part in selected:
            actual = (
                files[ext]
                if part is None
                else select_shard(files[ext], *map(int, part.split("/")))
            )
            required = suite_guard.planned(
                suite_guard.ACT, mem_config, "m", [ext], part or ""
            )
            assert Counter(
                arch_sources.relative_source(p, SUITE_ROOT).as_posix() for p in actual
            ) == Counter(c.source for c in required)
        if mem_config == "ddr":
            ordinary = {
                src
                for ext, paths in files.items()
                if ext not in DDR_ONLY
                for src in paths
            }
            routed = {SUITE_ROOT / name for name in extra}
            assert len(ordinary | routed) == 452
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


@pytest.fixture
def cached_memory(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Load the same scenario tables and reference checks used in simulation."""
    monkeypatch.syspath_prepend(str(REPO_ROOT / "verif"))
    return importlib.import_module("cocotb_tests.integration.rva23_memory")


def test_cached_memory_selection(cached_memory: Any) -> None:
    """Keep each opt-in case selectable with the X3 build and a nonempty matrix."""
    targets = REPO_ROOT / "verif/targets"
    profile = json.loads((targets / "rva23_non_h.json").read_text())
    tests = json.loads((targets / "rva23_non_h_tests.json").read_text())
    suite = tests["cached_memory_companion"]
    assert suite["memory_config"] == "ddr"
    assert suite["test"] == "rva23_cached_memory"
    entry = TEST_REGISTRY[suite["test"]]
    assert entry.hdl_toplevel_module == "cpu_top"
    args = entry.verilator_extra_args
    assert "--assert" in args and "-GENABLE_COHERENCE=1" in args
    for field, option in (("parameters", "-G"), ("defines", "-D")):
        for key, value in profile["build"][field].items():
            assert f"{option}{key}={value}" in args
    ddr = profile["memory"]["cached_ddr"]
    assert cached_memory.BASE == ddr["base"]
    assert cached_memory.END == ddr["base"] + ddr["size"]
    bench = importlib.import_module(entry.python_test_module)
    assert bench.__file__ is not None
    assert Path(bench.__file__).resolve() == REPO_ROOT / suite["source"]
    requirements = {e["name"]: e["tests"] for e in profile["extensions"]}
    matrices = {
        "Zic64b": (cached_memory.CBO_CASES, 16),
        "Ziccif": (cached_memory.FETCH_OFFSETS, 4),
        "Ziccrse": (cached_memory.LRSC_CASES, 16),
        "Ziccamoa": (cached_memory.AMO_CASES, 144),
        "Za64rs": (cached_memory.RESERVATIONS, 12),
    }
    assert suite["cases"].keys() == matrices.keys()
    for extension, (rows, count) in matrices.items():
        assert suite["source"] in requirements[extension]["existing"]
        test = getattr(bench, extension.lower())
        assert test.name == extension.lower() and test.module == bench.__name__
        assert not test.skip and not test.expect_fail and not test.expect_error
        assert (
            len(set(rows))
            == len(rows)
            == suite["cases"][extension]["scenarios"]
            == count
        )
    # The unfiltered run is seven tests: the five matrices above and two byte
    # matrices. The five-key cases map stays as it was; the byte matrices are
    # recorded and counted separately.
    byte_tests = {"test_byte_reservation_reuse": 720, "test_byte_amo_relations": 189}
    assert suite["byte_matrices"].keys() == byte_tests.keys()
    assert (
        set(entry.required_cases) == {m.lower() for m in matrices} | byte_tests.keys()
    )
    assert len(entry.required_cases) == 7 and "seven tests" in suite["selection"]
    assert "--testcase 'test_byte_.*'" in suite["selection"]
    tree = ast.parse(Path(bench.__file__).read_text())
    functions = {
        node.name: node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)
    }
    for name, count in byte_tests.items():
        test = getattr(bench, name)
        assert test.name == name and test.module == bench.__name__
        assert not test.skip and not test.expect_fail and not test.expect_error
        finishes = [
            call.args[0].value
            for call in ast.walk(functions[name])
            if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr == "finish"
            and call.args
            and isinstance(call.args[0], ast.Constant)
        ]
        assert finishes == [count] == [suite["byte_matrices"][name]["scenarios"]]
        assert (
            suite["source"]
            in requirements["Ziccrse" if "reservation" in name else "Ziccamoa"][
                "existing"
            ]
        )


@pytest.mark.parametrize("kind", ["zero", "clean", "flush", "inval"])
def test_cached_block_controls(cached_memory: Any, kind: str) -> None:
    """Corrupt each side of both boundaries and the internal sector split."""
    ref = cached_memory
    cpu, memory = bytearray(ref.DIRTY), bytearray(ref.COLD)
    if kind == "zero":
        cpu[64:128] = bytes(64)
    else:
        memory[64:128] = cpu[64:128]
    ref.check_block(kind, cpu, memory)
    for image in (cpu, memory):
        for index in (63, 64, 95, 96, 127, 128):
            image[index] ^= 1
            with pytest.raises(AssertionError):
                ref.check_block(kind, cpu, memory)
            image[index] ^= 1


def test_cached_fetch_controls(cached_memory: Any) -> None:
    """Detect both torn halfword combinations and a stale post-fence fetch."""
    check = cached_memory.check_fetch
    old, new = 0x13500513, 0x6CA4C593
    check(old, old, 10, 0x135, None)
    check(new, new, 11, 0x3DD, new)
    for bad in (0x1350C593, 0x6CA40513):
        with pytest.raises(AssertionError):
            check(bad, bad, 10, 0x135, None)
    with pytest.raises(AssertionError):
        check(old, old, 10, 0x135, new)
    with pytest.raises(AssertionError):
        check(new, old, 11, 0x3DD, None)
    with pytest.raises(AssertionError):
        check(new, new, 10, 0x135, None)


def test_cached_progress_controls(cached_memory: Any) -> None:
    """Reject an uncontended pass, permanent failure, stale retry and late success."""
    check = cached_memory.check_progress
    check(4, 7, 9, [7, 9], [1, 0], 100, 10)
    for lrs, scs, cycles, value in (
        ([9], [0], 100, 10),
        ([7, 9], [1, 1], 100, 10),
        ([7, 7], [1, 0], 100, 10),
        ([7, 9], [1, 0], 2001, 10),
        ([7, 9], [1, 0], 100, 9),
    ):
        with pytest.raises(AssertionError):
            check(4, 7, 9, lrs, scs, cycles, value)


def test_cached_amo_controls(cached_memory: Any) -> None:
    """Catch zero extension, a lost write, torn DMA and an inconsistent order."""
    check = cached_memory.check_amo
    initial, old, new = 0x80000001, 0xFFFFFFFF80000001, 0xF12DA29F
    check("amoadd", 4, initial, old, new, new, initial)
    check("amoadd", 4, initial, old, new, 0x9155673B, None)
    for observed, installed, final, dma in (
        (initial, new, new, new),
        (old, initial, 0x9155673B, None),
        (old, new, initial, new),
        (old, new, new, 0x8000A29F),
        (old, new, new, None),
    ):
        with pytest.raises(AssertionError):
            check("amoadd", 4, initial, observed, installed, final, dma)


def test_cached_reservation_controls(cached_memory: Any) -> None:
    """An invalidation signal alone and a spurious loss must both fail."""
    check = cached_memory.check_reservation
    check(31, [True, False], [0])
    check(32, [True, True], [])
    check(64, [True, True], [])
    with pytest.raises(AssertionError):
        check(31, [True, True], [0])
    with pytest.raises(AssertionError):
        check(8, [True, False], [])
    for offset in (32, 63, 64):
        with pytest.raises(AssertionError):
            check(offset, [True, False, True], [])


@pytest.fixture
def vector_oracle(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Use the same checker as the whole-core BRAM signature path."""
    import importlib

    monkeypatch.syspath_prepend(str(REPO_ROOT / "verif"))
    return importlib.import_module("cocotb_tests.vector.arch_signature")


def _compact_c_source(path: Path) -> str:
    """Read the firmware source for whitespace-insensitive checks."""
    source = re.sub(
        r"/\*.*?\*/|//[^\n]*", " ", path.read_text(encoding="utf-8"), flags=re.S
    )
    return "".join(source.split())


def test_vector_crypto_firmware_seeding(vector_oracle: Any) -> None:
    """Reconstruct the operands from the shared firmware initialization."""
    apps = REPO_ROOT / "sw/apps"
    firmware = apps / "vec_crypto_irq_test"
    main = _compact_c_source(firmware / "main.c")
    profile = _compact_c_source(firmware / "arch.h")
    common = _compact_c_source(apps / "vec_common/vec_test.h")
    assert '#include"../vec_common/vec_test.h"' in main
    assert '#include"arch.h"' in main

    hex_literal = r"(0[xX][0-9a-fA-F]+)"
    seed_loop = re.search(
        r"\bintmain\(void\)\{vt_enable_vector\(\);g_words=[^;{}#]+;"
        rf"uint64_tseed={hex_literal}[uU][lL]{{2}};"
        r"for\(unsignedw=0;w<3\*16;w\+\+\)"
        r"IMG\(IMAGES_BASE\)\[w\]=vt_rand\(&seed\);"
        r"#ifdefARCH_VLENif\(g_words!=ARCH_VLEN/32\)\{[^{}]*\}arch_cases\(\);#endif",
        main,
    )
    assert seed_loop is not None, (
        "main must seed all 48 words before the ARCH_VLEN guard"
    )
    assert "run_case(c);" in main[seed_loop.end() :], (
        "seeding must precede the IRQ sweep"
    )
    assert main.count("vt_rand(") == 1 and "vt_rand(" not in profile, (
        "the profile and IRQ sweep must share one seed loop"
    )

    assert "#defineIMG(addr)((volatileuint64_t*)(addr))" in main
    for index, image in enumerate(("IMG_STATE", "IMG_KEY", "IMG_V24", "IMG_RESULT")):
        offset = re.search(
            rf"#define{image}\(IMAGES_BASE\+{hex_literal}[uU][lL]\)", main
        )
        assert offset is not None and int(offset[1], 16) == index * 16 * 8, image

    generator = re.search(
        r"staticinlineuint64_tvt_rand\(uint64_t\*state\)\{uint64_tx=\*state;"
        r"x\^=x<<(\d+);x\^=x>>(\d+);x\^=x<<(\d+);"
        rf"\*state=x;returnx\*{hex_literal}[uU][lL]{{2}};\}}",
        common,
    )
    assert generator is not None, (
        "vt_rand must update the xorshift state before multiplying"
    )
    first, right, last = map(int, generator.groups()[:3])
    assert max(first, right, last) < 64, "vt_rand shift is outside the uint64_t width"
    multiplier = int(generator[4], 16)
    state = int(seed_loop[1], 16)
    mask = (1 << 64) - 1
    words = []
    for _ in range(3 * 16):
        state ^= (state << first) & mask
        state ^= state >> right
        state ^= (state << last) & mask
        words.append((state * multiplier) & mask)
    assert (words[:8], words[16:24], words[32:40]) == vector_oracle.operands()


def test_vector_crypto_firmware_answers(vector_oracle: Any) -> None:
    """Compare each active word in the firmware table with the scalar models."""
    source = (REPO_ROOT / "sw/apps/vec_crypto_irq_test/main.c").read_text()
    table = re.search(
        r"\banswers\s*\[\s*\]\s*\[\s*4\s*\]\s*=\s*\{(.*?)\}\s*;", source, re.S
    )
    assert table is not None, "missing firmware known-answer table"
    rows = re.findall(r"\{([^{}]*)\}", table.group(1))
    cases = (
        ("CLMUL", 4),
        ("SHA512-MS", 4),
        ("SHA512-CH", 4),
        ("SHA512-CL", 4),
        ("SHA256-MS", 2),
        ("SHA256-CH", 2),
        ("SHA256-CL", 2),
    )
    expected = vector_oracle.expected_results()
    for (name, active_words), row in zip(cases, rows, strict=True):
        actual = [
            int(word.strip().lower().removesuffix("ull"), 0)
            for word in row.strip().removesuffix(",").split(",")
        ]
        assert actual == [
            (expected[name] >> (64 * w)) & vector_oracle.MASK
            for w in range(active_words)
        ], name


@pytest.mark.parametrize("bits", (32, 64, 128, 256, 512))
def test_vector_minimum(vector_oracle: Any, bits: int) -> None:
    """Boundary fixtures include widths below the minimum RTL configuration."""
    exact = [bits // sew for sew in (8, 16, 32, 64)]
    small = [vl // 2 for vl in exact]
    vector_oracle.check_minimum(bits, bits // 8, exact)
    with pytest.raises(AssertionError, match=f"Zvl{bits}b: vlenb"):
        vector_oracle.check_minimum(bits, bits // 16, small)
    for index, sew in enumerate((8, 16, 32, 64)):
        if sew <= bits:
            damaged = exact.copy()
            damaged[index] -= 1
            with pytest.raises(AssertionError, match=f"Zvl{bits}b: e{sew} VLMAX"):
                vector_oracle.check_minimum(bits, bits // 8, damaged)


@pytest.mark.parametrize(("profile", "width"), (("x3", 256), ("alternate", 128)))
def test_vector_profile_signature(vector_oracle: Any, profile: str, width: int) -> None:
    """Pin the profile, enabled bodies and sensitivity to each corrupt result."""
    import importlib
    import json
    import random

    from test_run_cocotb import TEST_REGISTRY

    target = importlib.import_module("rva23")
    manifest = target.load_json(REPO_ROOT / target.MANIFEST)
    config = json.loads((REPO_ROOT / target.TEST_CONFIG).read_text())
    assert config["arch_test"]["vector_target_usable"] is False
    companion = config["vector_companions"]
    case = companion[profile]
    assert case["test"] == f"vec_arch_test_v{width}"
    entry = TEST_REGISTRY[case["test"]]
    assert entry.include_in_pytest and not entry.rerun_after_reset
    assert (
        entry.app_name == "vec_crypto_irq_test" and entry.hdl_toplevel_module == "frost"
    )
    wanted = set(target.simulator_args(manifest))
    if profile == "alternate":
        wanted.remove("-GVLEN=256")
        wanted.add("-GVLEN=128")
    assert wanted | {"--assert"} <= set(entry.verilator_extra_args)
    env = dict(entry.extra_env)
    assert env["FROST_COCOTB_MEM_CONFIG"] == "bram"
    assert int(env["FROST_ARCH_VECTOR_VLEN"]) == width
    assert env["EXTRA_CFLAGS"] == f"-DARCH_VLEN={width} -DCRYPTO_IRQ_CASE_MASK=0x038"
    assert int(env["FROST_CRYPTO_IRQ_CASE_MASK"], 0) == 0x38
    assert case["sha512_lmul"] * width == 256
    if profile == "x3":
        extensions = {row["name"]: row for row in manifest["extensions"]}
        assert case["minima"] == [f"Zvl{bits}b" for bits in (32, 64, 128, 256)]
        assert set(case["crypto"]) == {"Zvknhb", "Zvkn", "Zvknc", "Zvkng"}
        for name in case["minima"] + case["crypto"]:
            row = extensions[name]
            assert row["status"] == "implemented"
            assert name.lower() in manifest["device_tree"]["isa_extensions"]
            assert {companion["source"], companion["oracle"]} <= set(
                row["tests"]["existing"]
            )

    importlib.import_module("cocotb_tests.vector.test_vec_sha2_group").check_model()
    importlib.import_module("cocotb_tests.vector.test_vec_aes_group").check_model()
    importlib.import_module("cocotb_tests.vector.test_vec_ghash_group").check_models(
        random.Random(2034)
    )
    expected = vector_oracle.expected_results()
    common = {
        "AES",
        "ANDN",
        "ROR",
        "SHA256-CH",
        "SHA256-CL",
        "SHA256-MS",
        "SHA512-CH",
        "SHA512-CL",
        "SHA512-MS",
    }
    assert vector_oracle.WITNESSES == {
        "Zvkn": common,
        "Zvknc": common | {"CLMUL", "CLMULH"},
        "Zvkng": common | {"GHASH", "GMUL"},
    }
    assert {"restart-CH", "restart-CL", "restart-MS"} <= expected.keys()
    assert len(set(expected.values())) == len(expected) == case["results"] == 16
    assert case["vlenb"] == width // 8
    assert case["vlmax_m1"] == [width // sew for sew in vector_oracle.SEWS]
    assert case["illegal_groups"] == (15 if width == 128 else 12)


@pytest.mark.parametrize("width", (128, 256, 512))
def test_vector_profile_result_images(vector_oracle: Any, width: int) -> None:
    """The signature reader rejects any corrupt or omitted result word."""
    expected = vector_oracle.expected_results(width)
    fields = [
        0x800000000034112F,
        width // 8,
        *(width // sew for sew in vector_oracle.SEWS),
        15 if width == 128 else 12,
        16,
    ]
    record_words = 16 if width == 512 else 8
    words = [word for value in fields for word in (value & 0xFFFFFFFF, value >> 32)]
    for result in expected.values():
        words.extend(
            (result >> shift) & 0xFFFFFFFF for shift in range(0, 32 * record_words, 32)
        )
    assert "checked 16 results" in vector_oracle.verify(words, width)
    for bit in range(64):
        broken = words.copy()
        broken[bit // 32] ^= 1 << (bit % 32)
        with pytest.raises(AssertionError, match="misa"):
            vector_oracle.verify(broken, width)
    with pytest.raises(AssertionError, match="misa"):
        vector_oracle.verify(words, width, perf_counters=True)
    profiled = words.copy()
    profiled[0] |= 1 << 23
    vector_oracle.verify(profiled, width, perf_counters=True)
    for index, name in enumerate(expected):
        for word in range(record_words):
            broken = words.copy()
            broken[16 + record_words * index + word] ^= 1
            with pytest.raises(AssertionError, match=f"{name}: got"):
                vector_oracle.verify(broken, width)
    with pytest.raises(AssertionError, match="signature size"):
        vector_oracle.verify(words[:-1], width)
    for offset in (0, 2, 4, 6, 8, 10, 12, 14):
        broken = words.copy()
        broken[offset] = 0
        with pytest.raises(AssertionError):
            vector_oracle.verify(broken, width)


@pytest.mark.parametrize(
    ("rvy", "want_misa"),
    (
        (False, 0x800000000034112F),
        (True, 0x800000000134112F),
    ),
)
def test_vector_profile_misa_rvy_modes(
    vector_oracle: Any,
    monkeypatch: pytest.MonkeyPatch,
    rvy: bool,
    want_misa: int,
) -> None:
    """Expect Y on RVY builds and C on both designs."""
    width = 256
    expected = vector_oracle.expected_results(width)
    fields = [
        want_misa,
        width // 8,
        *(width // sew for sew in vector_oracle.SEWS),
        12,
        16,
    ]
    words = [word for value in fields for word in (value & 0xFFFFFFFF, value >> 32)]
    for result in expected.values():
        words.extend((result >> shift) & 0xFFFFFFFF for shift in range(0, 256, 32))
    monkeypatch.setattr(vector_oracle, "RVY", rvy)
    assert f"misa={want_misa:#018x}" in vector_oracle.verify(words, width)
    with pytest.raises(AssertionError, match="signature size"):
        vector_oracle.verify(words[:-1], width)
    for offset in (0, 2, 4, 6, 8, 10, 12, 14):
        broken = words.copy()
        broken[offset] = 0
        with pytest.raises(AssertionError):
            vector_oracle.verify(broken, width)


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


@pytest.mark.parametrize("ambient_sim", [None, "icarus"])
def test_arch_simulator_setting_is_child_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
    ambient_sim: str | None,
) -> None:
    """The arch entry point selects Verilator without changing the caller's SIM."""
    module = sys.modules[__name__]
    monkeypatch.setattr(os, "environ", {})
    if ambient_sim is not None:
        monkeypatch.setenv("SIM", ambient_sim)
    monkeypatch.setattr(module, "TESTS_DIR", tmp_path)
    monkeypatch.setattr(module, "ARCH_TEST_APP_DIR", tmp_path / "app")
    monkeypatch.setattr(module, "SIGNATURE_FILE", tmp_path / "signature")
    monkeypatch.setattr(module, "signature_location", lambda _: (0x1000, 4))
    monkeypatch.setattr(module, "record_run", lambda _: None)
    monkeypatch.setattr(CocotbRunner, "_get_sim_build_dir", lambda *_: tmp_path)
    monkeypatch.setattr(CocotbRunner, "_verilator_needs_rebuild", lambda *_: False)
    monkeypatch.setattr(
        CocotbRunner, "_update_verilator_toplevel_marker", lambda *_: None
    )

    def sim(
        command: list[str], *, env: dict[str, str], timeout: int
    ) -> subprocess.CompletedProcess[str]:
        assert env["SIM"] == "verilator"
        assert os.environ.get("SIM") == ambient_sim
        return subprocess.CompletedProcess(command, 0)

    def extension(extension: str, *, mem_config: str) -> list[Any]:
        assert os.environ.get("SIM") == ambient_sim
        result = run_simulation()
        assert result is not None and result.returncode == 0
        return []

    monkeypatch.setattr(module, "run_in_process_group", sim)
    monkeypatch.setattr(module, "run_extension_tests", extension)
    TestArchCompliance().test_arch_compliance("I", capsys)
    assert os.environ.get("SIM") == ambient_sim


# =============================================================================
# Standalone CLI
# =============================================================================


def main() -> int:
    """Run the selected arch tests and return the exit status."""
    parser = argparse.ArgumentParser(
        description="Run architecture cases against their reviewed signature oracles",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Examples:
  %(prog)s --extensions I M
  %(prog)s --all
  %(prog)s --test rv64i_m/I/src/addw-01.S
  %(prog)s --test rv32i_m/F/src/fadd_b1-01.S
  %(prog)s --mem-config ddr --fd-ddr-shard 1/3
  %(prog)s --zvk-shard bits --vlen 128 --mem-config ddr

Available extensions: {", ".join(SUPPORTED_EXTENSIONS)}
""",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--zvk-shard",
        nargs="+",
        choices=ZVK_SHARDS,
        help="Run one or more disjoint Zvk DDR shards against Spike at --vlen",
    )
    parser.add_argument(
        "--vlen", type=int, choices=ZVK_VLENS, help="Zvk vector length in bits"
    )
    group.add_argument(
        "--extensions",
        nargs="+",
        metavar="EXT",
        help="Extensions to test (e.g., I M C F)",
    )
    group.add_argument(
        "--all",
        action="store_true",
        help="Run all extensions available in the selected memory configuration",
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

    parser.add_argument(
        "--outcomes",
        type=Path,
        help="Write JSONL and require exactly the pinned CI assignment",
    )
    args = parser.parse_args()
    if args.outcomes and (
        not args.extensions or args.no_sim_filter or args.mem_config == "icache"
    ):
        parser.error("--outcomes requires a CI extension selection")
    if args.parallel != 1:
        parser.error(PARALLEL_UNSAFE_MESSAGE)
    if args.fd_ddr_shard and (
        args.mem_config != "ddr" or args.shard is not None or args.no_sim_filter
    ):
        parser.error("--fd-ddr-shard requires DDR and takes no other filters")
    if args.zvk_shard:
        if len(set(args.zvk_shard)) != len(args.zvk_shard):
            parser.error("Each Zvk shard can be selected only once")
        if (
            not args.vlen
            or args.mem_config != "ddr"
            or args.shard
            or args.no_sim_filter
        ):
            parser.error("--zvk-shard needs --vlen, DDR and no other shard or filter")
    elif args.vlen is not None:
        parser.error("--vlen requires --zvk-shard")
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

    if args.vlen is not None:
        return max(run_zvk_shard(name, args.vlen) for name in args.zvk_shard)

    if args.test is not None:
        return run_named_tests((args.test,), args.mem_config)
    if args.fd_ddr_shard:
        return run_named_tests(FD_DDR_SHARDS[args.fd_ddr_shard], args.mem_config)

    # Multi-extension mode
    extensions = SUPPORTED_EXTENSIONS if args.all else args.extensions
    if args.all and args.mem_config != "ddr":
        extensions = [ext for ext in extensions if ext not in DDR_ONLY]

    for ext in extensions:
        ext_suites = EXTENSION_SUITES.get(ext, DEFAULT_SUITES)
        if ext not in DDR_ONLY and not any(
            (SUITE_ROOT / suite / ext).is_dir() for suite in ext_suites
        ):
            print(f"Warning: Extension '{ext}' not found in test suite")

    print("=" * 60)
    print("RISC-V Architecture Test Results")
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

    # Local --all, icache, over-budget and custom shard runs also accept
    # programs outside CI. Strict artifact mode always requires the exact job.
    ci_selection = (
        not args.no_sim_filter
        and not args.all
        and args.mem_config != "icache"
        and not any(r.status == "FAIL" for r in all_results)
        and all(
            suite_guard.planned(
                suite_guard.ACT, args.mem_config, "m", [ext], args.shard or ""
            )
            for ext in extensions
        )
    )
    if args.outcomes or ci_selection:
        pin = suite_guard.check_pin(suite_guard.ACT, ARCH_TEST_DIR)
        records = [
            suite_guard.Outcome(
                suite_guard.ACT,
                pin,
                r.extension,
                r.test_name,
                "m",
                args.mem_config,
                64,
                256 if r.extension == "Zfa_H" else 0,
                args.shard or "",
                r.reference,
                r.status,
                r.body,
                r.message,
            )
            for r in all_results
        ]
        if args.outcomes:
            suite_guard.write_outcomes(args.outcomes, records)
        required = suite_guard.planned(
            suite_guard.ACT, args.mem_config, "m", extensions, args.shard or ""
        )
        try:
            suite_guard.reconcile(required, records)
        except ValueError as mismatch:
            print(mismatch)
            return 1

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
