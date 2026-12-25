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

"""Generate golden reference signatures with the Spike ISA simulator.

Compiles each riscv-arch-test assembly file for Spike, runs it, and
stores the resulting memory signature as the golden reference for
comparison against FROST's RTL simulation. Every test is built for RV64
(XLEN=64, FLEN=64), including the F and D tests that RV32 and RV64 share,
which the suite keeps under rv32i_m. References mirror the source path:
references/<suite>/<extension>/[<subdir>/]<test>.reference_output. Each test is built
from a copy with its malformed data constants repaired (repair_constants.py),
as the FROST build does.

The Zvk DDR shards call generate_one_reference with a temporary directory
and a specific VLEN. They use the same local VX and SHA register corrections
as FROST and keep the checked-in VLEN 128 signatures intact.

The DDR tier performs misaligned loads and stores in hardware (the CPU's
misaligned-access engine), which the pinned Spike cannot model. The eight
privilege tests of the load and store address-misaligned trap therefore have
a second reference for that tier, references_ddr/<suite>/<extension>/<test>,
from the Sail model that TestRIG uses (verif/testrig/sail_frost.json, with
misaligned loads and stores supported in the DDR region). --ddr-misaligned
generates those; --all generates both sets.

Run it inside the frost Docker image, which pins Spike and Sail, so the
references are reproducible.

Usage:
    ./generate_references.py --extensions I M A
    ./generate_references.py --extensions b15 --parallel 1
    ./generate_references.py --all
    ./generate_references.py --ddr-misaligned
    ./generate_references.py --test rv64i_m/I/src/add-01.S
    ./generate_references.py --test rv32i_m/F/src/fadd_b1-01.S
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

SCRIPT_DIR = Path(__file__).parent.resolve()
# repair_constants.py sits next to this script, which the tests also load by
# path, so make the directory importable in either case.
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
from arch_sources import b15_sample, reference_name, relative_source  # noqa: E402
from repair_constants import source_text  # noqa: E402

ARCH_TEST_DIR = SCRIPT_DIR / "riscv-arch-test"
SUITE_ROOT = ARCH_TEST_DIR / "riscv-test-suite"
REFERENCES_DIR = SCRIPT_DIR / "references"
DDR_REFERENCES_DIR = SCRIPT_DIR / "references_ddr"
SAIL_CONFIG = SCRIPT_DIR.parents[2] / "verif" / "testrig" / "sail_frost.json"
DDR_BASE = 0x8000_0000

# Tests whose DDR-tier reference comes from Sail with misaligned loads and
# stores supported in DDR; their Spike references (bram tier) expect the
# trap. Keep equal to DDR_MISALIGNED_TESTS in tests/test_arch_compliance.py.
DDR_MISALIGNED_TESTS = {
    f"rv64i_m/privilege/src/misalign-{op}-01.S"
    for op in ("lh", "lhu", "lw", "lwu", "ld", "sh", "sw", "sd")
}

# Suite directories under riscv-test-suite that each extension's tests come
# from. rv64i_m holds the RV64 tests. The F and D tests that RV32 and RV64
# share (fadd, fmadd, fdiv, fsqrt, fcvt.w.s, fcvt.s.d, ...) exist only under
# rv32i_m; rv64i_m/F and rv64i_m/D hold just the RV64-only conversions and
# moves. Only tests whose RVTEST_ISA lists RV64 are selected, and only the .S
# files directly in each src directory (the *_b15 fused multiply-add sets in
# its subdirectories have a dedicated b15 sample). This must match EXTENSION_SUITES in
# tests/test_arch_compliance.py.
DEFAULT_SUITES = ("rv64i_m",)
# The vector crypto tests (Zvk) are under rv32i_m too, and declare RV64.
EXTENSION_SUITES: dict[str, tuple[str, ...]] = {
    "F": ("rv64i_m", "rv32i_m"),
    "D": ("rv64i_m", "rv32i_m"),
    "Zvk": ("rv32i_m",),
    # rv64i_m/Zfh holds the 64-bit integer conversions.
    "Zfh": ("rv64i_m", "rv32i_m"),
}

# The submodule's riscof env for the rv64 Spike reference build.
SPIKE_ENV_DIR = ARCH_TEST_DIR / "riscof-plugins" / "rv64" / "spike_simple" / "env"


def _signature_alignment(header: Path) -> tuple[int, int]:
    """Return the .align operands before begin_signature and end_signature.

    Macro continuation lines are joined first, and an operand that names a
    #define in the same header is resolved. Exits with an error when either
    bound has no numeric alignment.
    """
    text = header.read_text().replace("\\\n", " ")
    # A numeric #define, optionally followed by a // or /* */ comment.
    define_re = r"^\s*#define\s+(\w+)\s+(\d+)\s*(?://.*|/\*.*\*/)?\s*$"
    defines = dict(re.findall(define_re, text, re.MULTILINE))
    alignments = []
    for label in ("begin_signature", "end_signature"):
        match = re.search(rf"\.align\s+(\w+)\s*;\s*\.global\s+{label}\b", text)
        operand = defines.get(match.group(1), match.group(1)) if match else ""
        if not operand.isdigit():
            sys.exit(f"Error: {header}: no numeric .align before {label}")
        alignments.append(int(operand))
    return alignments[0], alignments[1]


def spike_env() -> Path:
    """Return the Spike env directory after checking its signature bounds.

    The signature region [begin_signature, end_signature) includes the
    trailing .align padding, so the Spike env and FROST's model_test.h must
    align both bounds alike, or the signatures differ by padding words. The
    bounds must also be at least 8-byte aligned: the FLEN=64 signature
    stores (fsd) must not misalign, and the pinned Spike has no --misaligned.
    """
    spike_align = _signature_alignment(SPIKE_ENV_DIR / "model_test.h")
    frost_align = _signature_alignment(SCRIPT_DIR / "model_test.h")
    if spike_align != frost_align:
        sys.exit(
            f"Error: signature alignment (begin, end) is {spike_align} in the Spike env "
            f"but {frost_align} in model_test.h; make FROST_SIG_ALIGN match the env."
        )
    if min(spike_align) < 3:
        sys.exit(
            f"Error: signature alignment {spike_align} is below 8 bytes (.align 3)."
        )
    return SPIKE_ENV_DIR


# Base ISA for signature references. test_march adds each test's extensions
# and removes C for the tests in NO_COMPRESS_TESTS below.
FROST_MARCH = (
    "rv64imafdc_zicsr_zifencei_zicboz_zfa_zfh_zba_zbb_zbc_zbs_zbkb_zbkc_zbkx_zicond"
)

# arch_test.h resumes at (mepc & ~3) + 8, requiring a 4-byte test op
# plus two c.nops. Compression makes it resume mid-instruction and makes
# signatures depend on the link map. Keep this set equal to the Makefile.
# The base test ISA excludes Zcb, so lh, lhu, sh, and lwu are not compressed.
# Branch and jump tests retain C because it changes target alignment requirements.
NO_COMPRESS_TESTS = {
    "misalign-ld-01",
    "misalign-lw-01",
    "misalign-sw-01",
    "misalign-sd-01",
}


# The default scalar matrix excludes vector extensions. Generate their references with
# --extensions Zvk. Each test turns on mstatus.VS itself. The committed
# references are for VLEN 128. The suite skips a case when AVL * SEW exceeds
# VLEN, so each DDR shard requests its own zvl<N>b for both GCC and Spike.
# Keep FROST_VECTOR_MARCH equal to VECTOR_ARCH in
# tests/test_arch_compliance.py.
VECTOR_EXTENSIONS = {"Zvk"}
FROST_VECTOR_MARCH = "rv64imafdcv_zicsr_zifencei_zvbb_zvbc_zvkg_zvkned_zvknhb_zvkt"
SPIKE_VECTOR_ISA = f"{FROST_VECTOR_MARCH}_zvl128b"

# Zcb, Zimop and Zcmop tests (by filename prefix) build and run with these
# extensions added, so the other tests keep their code layout and
# references. Keep ZC_MOP_TESTS in the Makefile equal.
ZC_MOP_TEST_PREFIXES = (
    "clbu", "clh", "cmul", "cnot", "csb", "csext", "csh", "czext", "mop.", "c.mop.",
)  # fmt: skip
ZC_MOP_EXTENSIONS = "_zcb_zimop_zcmop"


def is_zc_mop_test(test_name: str) -> bool:
    """Return whether a test needs the Zcb/Zimop/Zcmop march and Spike ISA."""
    return test_name.startswith(ZC_MOP_TEST_PREFIXES)


def test_march(test_name: str, extension: str = "") -> str:
    """Return the gcc -march for one test (drops C for NO_COMPRESS_TESTS)."""
    if extension in VECTOR_EXTENSIONS:
        return FROST_VECTOR_MARCH
    march = FROST_MARCH
    if test_name in NO_COMPRESS_TESTS:
        march = march.replace("imafdc", "imafd")
    if is_zc_mop_test(test_name):
        march += ZC_MOP_EXTENSIONS
    return march


# spike --isa. It keeps C even for the NO_COMPRESS_TESTS builds: the
# framework's fixed-length LA()/trap-prolog macros pad with c.nops that
# execute (.option rvc; .align; .option norvc in arch_test.h) regardless
# of the march, and a no-C Spike also changes misaligned-jump legality
# (the privilege misalign references).
SPIKE_ISA = (
    "rv64imafdc_zicsr_zifencei_zicboz_zfa_zfh_zba_zbb_zbc_zbs_zbkb_zbkc_zbkx_zicond"
)

FROST_ABI = "lp64"

# Extensions that FROST supports and that have tests in the suite.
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
    # No F_Zcf: C.FLW/C.FSW are exactly the slots RV64C reinterprets
    # as C.LD/C.SD, so Zcf is an RV32-only extension.
    "D_Zcd",
    "hints",
    # Zicboz's cbo.zero; the pinned suite has no RV64 Zicbom tests.
    "CMO",
    # Zfa (F and D forms), and Zfh.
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

# Allowed filename prefixes for extensions where only a subset of tests
# applies. All 21 RV64 privilege files at this pin match the prefixes.
# CMO supplies the Zicboz cbo.zero test. The K directory supplies
# Zbkb's pack/packh/packw/brev8 tests (zip/unzip are RV32-only) and Zbkx's
# xperm4/xperm8. The B directory supplies the Zbc/Zbkc carry-less multiply
# tests.
EXTENSION_TEST_FILTERS: dict[str, set[str]] = {
    "privilege": {"ebreak", "ecall", "misalign"},
    "K": {"pack", "packh", "packw", "brev8", "xperm4", "xperm8"},
    "CMO": {"cbo.zero"},
    # Zfh supplies the half-precision tests. Moves, loads, stores, FCLASS, sign
    # injection and the conversions to half run in full. The other operations
    # run their special-value (b1) and rounding (b3) sets; fused forms have b1
    # only in nested directories. Conversions to integers add rounding near
    # integers (b24, b29), and FSQRT significand patterns (b9, b20).
    "Zfh": {
        "flh",
        "fsh",
        "fmv.",
        "fclass",
        "fsgnj",
        "fcvt.s.h",
        "fcvt.d.h",
        "fcvt.h.",
        *(f"fcvt.{i}.h_b{n}-" for i in ("w", "wu", "l", "lu") for n in (1, 24, 29)),
        *(f"f{op}_b1-" for op in ("min", "max", "eq", "lt", "le")),
        *(f"f{op}_b{n}-" for op in ("add", "sub", "mul", "div") for n in (1, 3)),
        *(f"f{op}_b3-" for op in ("madd", "msub", "nmadd", "nmsub")),
        *(f"fsqrt_b{n}-" for n in (1, 9, 20)),
    },
}

# Excluded by filename prefix. The C directory's Zcb tests run: FROST
# implements Zcb.
# For the original VLEN 128 inputs, three VX files clobber the data pointer
# and two e32 SHA files overlap operands. The e64 SHA cases all skip at 128.
# Only the counted DDR shards use the corrected copies, including e64 SHA.
# Five more files exercise unimplemented SM3/SM4 instructions.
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


RISCV_PREFIX = os.environ.get("RISCV_PREFIX", "riscv64-linux-")

# cbo.zero zeroes the 64-byte block around each signature slot, so the CMO
# signatures depend on begin_signature modulo 64. FROST's begin_signature is
# 4 KiB aligned (tests/test_arch_compliance.py checks it is block aligned);
# the Spike env's 16-byte bound leaves it at 16 modulo 64. These references
# are built with the bound raised to the block size, which leaves the
# signature length unchanged.
BLOCK_ALIGNED_SIGNATURE_EXTENSIONS = {"CMO"}
CBO_BLOCK_ALIGN = 6  # log2 of riscv_pkg::CboZeroBlockBytes


def block_aligned_env(env_dir: Path, out_dir: Path) -> Path:
    """Copy the Spike env with begin_signature aligned to the cbo.zero block."""
    shutil.copytree(env_dir, out_dir)
    header = out_dir / "model_test.h"
    text = header.read_text()
    aligned, count = re.subn(
        r"\.align\s+\d+\s*;(\s*\\?\s*)\.global\s+begin_signature",
        rf".align {CBO_BLOCK_ALIGN};\1.global begin_signature",
        text,
    )
    if count != 1:
        sys.exit(f"Error: {header}: no single begin_signature bound to align")
    header.write_text(aligned)
    return out_dir


def declares_rv64(test_src: Path) -> bool:
    """Return True if the test's RVTEST_ISA string lists an RV64 ISA."""
    match = re.search(r'RVTEST_ISA\("([^"]*)"\)', test_src.read_text(errors="replace"))
    return match is not None and "RV64" in match.group(1)


def reference_path(test_src: Path) -> Path:
    """Return the reference path, including any nested source directory."""
    # Path shape: .../riscv-test-suite/<suite>/<extension>/src/[<subdir>/]<test>.S
    return REFERENCES_DIR / reference_name(relative_source(test_src, SUITE_ROOT))


def discover_tests(extension: str) -> list[Path]:
    """Find the RV64 .S test files for an extension, applying filters."""
    if extension == "b15":
        return b15_sample(SUITE_ROOT)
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
    return tests


def test_defines(test_src: Path) -> list[str]:
    """Extract the compile defines a test declares in its RVTEST_CASE strings.

    riscof parses `def NAME=True` clauses from each case string and passes
    them as -D flags; this standalone flow does the same. Every test
    defines TEST_CASE_1 (gating its body); tests that need the framework
    trap handler additionally define rvtest_mtrap_routine.
    """
    text = test_src.read_text(errors="replace")
    names = sorted(set(re.findall(r"def\s+(\w+)\s*=\s*True", text)))
    return [f"-D{name}=True" for name in names]


def sail_ddr_misaligned_config(out_dir: Path) -> Path:
    """Write sail_frost.json with misaligned loads and stores allowed in DDR.

    Every other region keeps its address-misaligned exception, as FROST's
    misaligned-access engine serves only cached DDR.
    """
    text = re.sub(r"^\s*//.*$", "", SAIL_CONFIG.read_text(), flags=re.M)
    config = json.loads(text)
    ddr = [
        r
        for r in config["memory"]["regions"]
        if int(r["base"]["value"], 16) == DDR_BASE
    ]
    if len(ddr) != 1:
        sys.exit(f"Error: {SAIL_CONFIG}: expected one region at {DDR_BASE:#x}")
    ddr[0]["attributes"]["misaligned_exceptions"]["load_store"] = {"None": None}
    path = out_dir / "sail_ddr_misaligned.json"
    path.write_text(json.dumps(config))
    return path


def generate_one_reference(
    test_src: Path,
    env_dir: Path,
    verbose: bool = False,
    model: str = "spike",
    *,
    zvk_vlen: int | None = None,
    output_dir: Path | None = None,
) -> tuple[str, str, str]:
    """Compile a test, run it on Spike (or Sail), and save the signature.

    model "sail" writes the DDR-tier reference of a DDR_MISALIGNED_TESTS test.
    A Zvk shard must supply a separate output directory for its VLEN.
    Returns (test_name, status, message) where status is
    "OK", "SKIP", or "ERROR".
    """
    source = relative_source(test_src, SUITE_ROOT)
    test_name = source.as_posix()
    extension = source.parts[1]
    ref_path = reference_path(test_src)
    march = test_march(test_src.stem, extension)
    vector_isa = SPIKE_VECTOR_ISA
    if zvk_vlen is not None:
        if extension != "Zvk" or model != "spike" or output_dir is None:
            raise ValueError("Zvk needs Spike and a separate reference directory")
        march = vector_isa = f"{FROST_VECTOR_MARCH}_zvl{zvk_vlen}b"
        ref_path = output_dir / ref_path.name
    if model == "sail":
        ref_path = DDR_REFERENCES_DIR / ref_path.relative_to(REFERENCES_DIR)
    ref_path.parent.mkdir(parents=True, exist_ok=True)

    defines = test_defines(test_src)

    with tempfile.TemporaryDirectory() as tmpdir:
        if source.parts[1] in BLOCK_ALIGNED_SIGNATURE_EXTENSIONS:
            env_dir = block_aligned_env(env_dir, Path(tmpdir) / "env")
        elf_path = Path(tmpdir) / "test.elf"
        sig_path = Path(tmpdir) / "test.sig"
        repaired_src = Path(tmpdir) / "test.S"
        repaired_src.write_text(source_text(test_src, counted_zvk=zvk_vlen is not None))

        cc = f"{RISCV_PREFIX}gcc"
        # FLEN=64: FROST has the D extension (64-bit FP registers).
        cmd = [
            cc,
            f"-march={march}",
            f"-mabi={FROST_ABI}",
            "-static",
            "-fno-pie",
            "-no-pie",
            "-fno-stack-protector",
            "-mcmodel=medany",
            "-fvisibility=hidden",
            "-nostdlib",
            "-nostartfiles",
            "-g",
            f"-T{env_dir / 'link.ld'}",
            f"-I{env_dir}",
            f"-I{ARCH_TEST_DIR / 'riscv-test-suite' / 'env'}",
            "-DXLEN=64",
            "-DFLEN=64",
            *defines,
            "-o",
            str(elf_path),
            str(repaired_src),
        ]
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            msg = result.stderr.strip().split("\n")[-1] if result.stderr else "unknown"
            return test_name, "SKIP", f"Compile failed: {msg}"

        # spike_env checks alignment for FLEN=64 signature stores. Deliberate
        # misalignment tests install the framework trap handler.
        if model == "sail":
            label = "Sail"
            run_cmd = [
                os.environ.get("FROST_SAIL_RISCV_SIM", "sail_riscv_sim"),
                "--config-override",
                str(sail_ddr_misaligned_config(Path(tmpdir))),
                "--test-signature",
                str(sig_path),
                "--signature-granularity",
                "4",
                str(elf_path),
            ]
        else:
            label = "Spike"
            spike_isa = (
                vector_isa
                if extension in VECTOR_EXTENSIONS
                else f"{SPIKE_ISA}{ZC_MOP_EXTENSIONS if is_zc_mop_test(test_src.stem) else ''}"
            )
            run_cmd = [
                os.environ.get("FROST_SPIKE", "spike"),
                f"--isa={spike_isa}",
                f"+signature={sig_path}",
                "+signature-granularity=4",
                str(elf_path),
            ]
        try:
            result = subprocess.run(
                run_cmd,
                capture_output=True,
                text=True,
                timeout=60,
            )
        except subprocess.TimeoutExpired:
            return test_name, "SKIP", f"{label} timed out"

        if result.returncode != 0:
            msg = result.stderr.strip().split("\n")[-1] if result.stderr else "unknown"
            return test_name, "ERROR", f"{label} failed: {msg}"

        if not sig_path.exists() or sig_path.stat().st_size == 0:
            return test_name, "ERROR", f"{label} produced no signature"

        shutil.copy2(sig_path, ref_path)

        lines = ref_path.read_text().strip().split("\n")
        return test_name, "OK", f"{len(lines)} words"


def _worker(args: tuple[str, str, bool]) -> tuple[str, str, str]:
    """Worker for parallel reference generation."""
    test_src_str, env_dir_str, verbose = args
    return generate_one_reference(Path(test_src_str), Path(env_dir_str), verbose)


def main() -> int:
    """Generate golden reference signatures using Spike."""
    parser = argparse.ArgumentParser(
        description="Generate golden reference signatures using Spike",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--extensions", nargs="+", metavar="EXT")
    group.add_argument("--all", action="store_true")
    group.add_argument("--test", metavar="PATH")
    group.add_argument(
        "--ddr-misaligned",
        action="store_true",
        help="generate only the Sail DDR-tier references of DDR_MISALIGNED_TESTS",
    )
    parser.add_argument("--parallel", type=int, default=8, metavar="N")
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args()

    targets = {"vm_sv39", "Zfa_H"}
    if targets.intersection(args.extensions or ()) or (
        args.test and targets.intersection(Path(args.test).parts)
    ):
        parser.error(
            "Sv39 and FLI.H use target_reference.py, outside the Spike selector"
        )

    if not shutil.which(os.environ.get("FROST_SPIKE", "spike")):
        print(
            "Error: spike not found in PATH. "
            "Run this script in the frost Docker image (scripts/frost.py run)."
        )
        return 1
    if not shutil.which(f"{RISCV_PREFIX}gcc"):
        print(
            f"Error: {RISCV_PREFIX}gcc not found in PATH. "
            "Run this script in the frost Docker image (scripts/frost.py run)."
        )
        return 1

    env_dir = spike_env()

    if args.ddr_misaligned:
        return generate_ddr_misaligned(env_dir, args.verbose)

    # Single test mode
    if args.test:
        test_path = SUITE_ROOT / args.test
        if not test_path.exists():
            print(f"Error: Test not found: {args.test}")
            return 1
        if not declares_rv64(test_path):
            print(f"Error: {args.test} does not list RV64 in its RVTEST_ISA")
            return 1
        name, status, msg = generate_one_reference(test_path, env_dir, args.verbose)
        print(f"{name:40s} {status}  {msg}")
        return 0 if status == "OK" else 1

    extensions = [*SUPPORTED_EXTENSIONS, "b15"] if args.all else args.extensions

    print(f"Generating references for: {', '.join(extensions)}")
    print(f"march: {FROST_MARCH}  spike --isa: {SPIKE_ISA}")
    print(f"Output: {REFERENCES_DIR}/")
    print()

    total_ok = 0
    total_skip = 0
    total_error = 0

    for ext in extensions:
        tests = discover_tests(ext)
        if not tests:
            print(f"{ext}: no tests found, skipping")
            continue

        print(f"{ext} ({len(tests)} tests):")
        work_items = [(str(t), str(env_dir), args.verbose) for t in tests]

        results = []
        if args.parallel > 1 and len(tests) > 1:
            with ProcessPoolExecutor(max_workers=args.parallel) as executor:
                futures = {executor.submit(_worker, item): item for item in work_items}
                for future in as_completed(futures):
                    results.append(future.result())
        else:
            for item in work_items:
                results.append(_worker(item))

        # Sort by test name for consistent display
        results.sort(key=lambda r: r[0])

        n_ok = n_skip = n_err = 0
        for name, status, msg in results:
            if status == "OK":
                n_ok += 1
                if args.verbose:
                    print(f"  {name:40s} OK  ({msg})")
            elif status == "SKIP":
                n_skip += 1
                print(f"  {name:40s} SKIP  ({msg})")
            else:
                n_err += 1
                print(f"  {name:40s} ERROR  ({msg})")

        if ext == "b15" and n_skip:
            return 1
        print(f"  => {n_ok} OK, {n_skip} SKIP, {n_err} ERROR")
        total_ok += n_ok
        total_skip += n_skip
        total_error += n_err

    print()
    print(f"Total: {total_ok} OK, {total_skip} SKIP, {total_error} ERROR")
    print(f"References stored in: {REFERENCES_DIR}/")
    if args.all and generate_ddr_misaligned(env_dir, args.verbose) != 0:
        return 1
    return 1 if total_error > 0 else 0


def generate_ddr_misaligned(env_dir: Path, verbose: bool) -> int:
    """Generate the Sail DDR-tier references of DDR_MISALIGNED_TESTS."""
    if not shutil.which(os.environ.get("FROST_SAIL_RISCV_SIM", "sail_riscv_sim")):
        print(
            "Error: sail_riscv_sim not found in PATH. Run this script in the frost image."
        )
        return 1
    errors = 0
    for rel in sorted(DDR_MISALIGNED_TESTS):
        name, status, msg = generate_one_reference(
            SUITE_ROOT / rel, env_dir, verbose, model="sail"
        )
        print(f"{name:40s} {status}  (Sail, DDR) {msg}")
        errors += status != "OK"
    print(f"References stored in: {DDR_REFERENCES_DIR}/")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
