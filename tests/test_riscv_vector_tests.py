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

r"""Run the self-checking riscv-vector-tests (chipsalliance) tests.

The suite's Go generator splits each instruction form into assembly programs.
Spike then runs each test once to record the expected results,
the merger folds them into the test, and the finished test checks itself. The
image carries the generator, merger and patcher in /opt/riscv-vector-tests
(override with RISCV_VECTOR_TESTS_DIR). Before Spike records the unordered FP
sums, rvv_sum_operands.py gives cases with vl > 0 operands with one result and
one flag set across reduction trees. Every sum checks fflags. Run the commands
below from the repository root in the frost image.

    ./scripts/frost.py run python3 tests/test_riscv_vector_tests.py --pattern '^vadd\.vv$'
    ./scripts/frost.py run python3 tests/test_riscv_vector_tests.py --vlen 256 --shard 1/20
    ./scripts/frost.py run python3 tests/test_riscv_vector_tests.py --list

Without --rtl the finished tests run on Spike. With --rtl the runner builds
FROST DDR images and a vector core at the selected VLEN. These images use
the physical ISA adapter, which checks RV64 and requires a nonzero test
number before a labeled U-mode exit ECALL. Cocotb is the default. The native C++
harness can run several processes sharing one model.

    ./scripts/frost.py run python3 tests/test_riscv_vector_tests.py --rtl \
        --simulator native --rtl-jobs 2 --vlen 128 --class float --shard 1/20

The pytest entry points run a small Spike sample and check the integer
corner selection and Spike comparisons (pytest -k integer_corner). Dispatch
integer_corners to run those separate boundary programs on RTL. The pytest
simulation entry points are skipped unless FROST_RVV_TESTS_RTL=1 is set.
"""

import argparse
import csv
import hashlib
import heapq
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zlib
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from functools import cache
from pathlib import Path

import pytest

import rvv_simulator
import rvv_sum_operands
from rvv_simulator import IMAGE_FILES, VectorSimulator, VectorTestResult, image_hash

TESTS_DIR = Path(__file__).parent.resolve()
REPO_ROOT = TESTS_DIR.parent
RISCV_TESTS_APP_DIR = REPO_ROOT / "sw" / "apps" / "riscv_tests"

SUITE_DIR = Path(
    os.environ.get("RISCV_VECTOR_TESTS_DIR", "/opt/riscv-vector-tests")
).resolve()
RISCV_PREFIX = os.environ.get("RISCV_PREFIX", "riscv64-linux-")

SUPPORTED_VLENS = (128, 256, 512)
DEFAULT_VLEN = 128

# The default vector build includes both BF16 conversions and widening MAC.
# Only the Spike-only selection includes the ShangMi configurations.
RTL_MARCH = "rv64gcv_zvbb_zvbc_zfh_zvfh_zvkg_zvkned_zvknha_zfbfmin_zvfbfmin_zvfbfwma"
MARCH = RTL_MARCH + "_zvksed_zvksh"
DEFAULT_DDR_BYTES = 8 * 1024 * 1024
# Compiler options the suite's Makefile uses; the defines and code-generation
# options are also passed to the FROST build.
GCC_TEST_OPTIONS = [
    "-fvisibility=hidden",
    "-DENTROPY=0xdeadbeef",
    "-DLFSR_BITS=9",
    "-fno-tree-loop-distribute-patterns",
]
GCC_OPTIONS = [
    "-static",
    "-mcmodel=medany",
    "-nostdlib",
    "-nostartfiles",
    *GCC_TEST_OPTIONS,
]

# Cycles for one test in simulation. The tests average about 34 thousand
# instructions and the largest about 94 thousand, with cold DDR on every
# first touch; the figure is a ceiling, not a measurement.
DEFAULT_RTL_MAX_CYCLES = "20000000"

# Instruction forms covered by the sample that CI runs: integer, widening,
# floating point, load, mask, crypto, and carry-less multiply.
SAMPLE_PATTERN = (
    r"^(vadd\.vv|vwmul\.vv|vfadd\.vv|vle8\.v|vmseq\.vv|vsha2ms\.vv|vclmul\.vv)$"
)

# Instruction forms selected for the RTL smoke sample: integer arithmetic
# and compare plus unit-stride, whole-register and mask memory operations.
RTL_SAMPLE_PATTERN = r"^(vadd\.vv|vmseq\.vv|vle8\.v|vle32\.v|vse16\.v|vse64\.v|vl2re8\.v|vs2r\.v|vlm\.v|vsm\.v)$"


# Subdirectories of the work directory that one run fills.
PIPELINE_DIRECTORIES = ("stage1", "stage2", "patch", "bin1", "bin2", "images")


def suite_available() -> bool:
    """Return whether the image carries the generator, merger and patcher."""
    return all(
        (SUITE_DIR / "build" / tool).is_file()
        for tool in ("generator", "merger", "pspike")
    )


def varch(vlen: int) -> str:
    """Return the Spike ISA suffix for a hardware vector length."""
    return f"zvl{vlen}b_zve64d_zfh_zfhmin_zvfh"


def spike_isa(vlen: int, march: str = MARCH) -> str:
    """Return the Spike ISA string for a hardware vector length."""
    return f"{march}_{varch(vlen)}"


def parse_makefrag(text: str) -> list[str]:
    """Return the test names from the generator's Makefrag."""
    names = []
    for line in text.splitlines()[1:]:
        name = line.strip().rstrip("\\").strip()
        if name:
            names.append(name)
    if len(set(names)) != len(names):
        raise ValueError("duplicate test name in generator Makefrag")
    return names


def parse_shard(spec: str) -> tuple[int, int]:
    """Parse K/N (1-based) into (index, count).

    >>> parse_shard("2/5")
    (2, 5)
    """
    match = re.fullmatch(r"(\d+)/(\d+)", spec)
    if not match:
        raise argparse.ArgumentTypeError(f"shard must be K/N, got {spec!r}")
    index, count = int(match.group(1)), int(match.group(2))
    if not 1 <= index <= count:
        raise argparse.ArgumentTypeError(f"shard {spec!r}: need 1 <= K <= N")
    return index, count


# Instruction classes for sharding by kind. A test belongs to the first class
# whose rule matches its mnemonic; "integer" takes the rest.
INSTRUCTION_CLASSES = (
    "load-store",
    "crypto",
    "bitmanip",
    "float",
    "mask-permute-reduce",
    "integer",
)
_CRYPTO = re.compile(r"v(aes|sha2|sm3|sm4|ghsh|gmul)")
_BITMANIP = re.compile(r"v(andn|brev8?|rev8|clz|ctz|cpop_v|rol|ror|wsll|clmulh?)(_|$)")
_LOAD_STORE = re.compile(r"v[ls][a-z0-9]*_v")
_MASK_PERMUTE_REDUCE = re.compile(
    r"v(m(and|nand|andn|or|nor|orn|xor|xnor)_mm|m(sbf|sif|sof)_m|iota|id_v|cpop_m|first"
    r"|w?red|slide|rgather|compress|mv[1248]r|mv_[sx]_[sx]|fmv_[fs]_[sf]|fslide)"
)


def instruction_class(test_name: str) -> str:
    """Return the class of a generated test, such as vadd_vv-0 or vle8_v-3.

    >>> [instruction_class(n) for n in ("vle8_v-0", "vfadd_vv-1", "vadd_vv-0")]
    ['load-store', 'float', 'integer']
    """
    mnemonic = test_name.rsplit("-", 1)[0]
    if _CRYPTO.match(mnemonic):
        return "crypto"
    if _BITMANIP.match(mnemonic):
        return "bitmanip"
    if mnemonic.startswith("vfirst") or _MASK_PERMUTE_REDUCE.match(mnemonic):
        return "mask-permute-reduce"
    if mnemonic.startswith(("vf", "vmf")):
        return "float"
    if _LOAD_STORE.fullmatch(mnemonic):
        return "load-store"
    return "integer"


def one_per_form(names: list[str], vlen: int) -> list[str]:
    """Spread selections across the LMUL-ordered splits and rotate by VLEN."""
    forms: dict[str, list[int]] = defaultdict(list)
    for name in names:
        form, split = name.rsplit("-", 1)
        forms[form].append(int(split))
    selected = []
    for form, splits in sorted(forms.items()):
        count = len(splits)
        offset = zlib.crc32(form.encode()) + SUPPORTED_VLENS.index(vlen) * count // 3
        selected.append(f"{form}-{sorted(splits)[offset % count]}")
    return selected


def cycle_weight(source: Path, vlen: int) -> int:
    """Estimate work from the setup code and whole-register checks in a split."""
    code = source.read_bytes().split(b"RVTEST_CODE_END", 1)[0]
    checks = 0
    for word in re.findall(rb"^\s*\.word 0x([0-9a-fA-F]+)", code, re.M):
        insn = int(word, 16)
        if insn & 127 == 0x0B:
            checks += (insn >> 21 & 15) * (vlen // 64) + (insn >> 20 & 1)
    return code.count(b"\n") + 12 * checks


def calibrated_shard_weights(
    source: dict[str, int], vlen: int, profile: bytes, one: bool
) -> dict[str, int]:
    """Use measured weights for named programs and a scale for each other split."""
    measured: dict[str, int] = {}
    scales: dict[str, tuple[int, int]] = {}
    for row in csv.DictReader(profile.decode().splitlines()):
        if int(row["vlen"]) != vlen:
            continue
        name = row["name"]
        weight = int(row["cycles" if one else "shard_weight"])
        if name in measured or weight <= 0:
            raise ValueError(f"cycle profile: duplicate or invalid weight for {name}")
        measured[name] = weight
        if row["form_weight"]:
            form = name.rsplit("-", 1)[0]
            numerator = int(row["cycles" if one else "form_weight"])
            denominator = int(row["source_weight"])
            if form in scales or min(numerator, denominator) <= 0:
                raise ValueError(f"cycle profile: invalid scale for {form}")
            scales[form] = numerator, denominator

    weights = {}
    for name, estimate in source.items():
        if name in measured:
            weights[name] = measured[name]
        else:
            form = name.rsplit("-", 1)[0]
            if form not in scales:
                raise ValueError(f"cycle profile: missing VLEN {vlen} scale for {form}")
            numerator, denominator = scales[form]
            weights[name] = max(1, estimate * numerator // denominator)
    return weights


def shard_weights(
    stage1: Path, names: list[str], vlen: int, profile: bytes, *, one: bool = False
) -> dict[str, int]:
    """Read wall times for a measured selection, or estimate work in cycles."""
    if profile.startswith(b"vlen,name,main_ms,complete_ms"):
        weights = {}
        for row in csv.DictReader(profile.decode().splitlines()):
            if int(row["vlen"]) != vlen:
                continue
            name = row["name"]
            times = [int(row[key]) for key in ("main_ms", "complete_ms") if row[key]]
            if name in weights or not times or min(times) <= 0:
                raise ValueError(
                    f"wall-time profile: invalid or duplicate time for {name}"
                )
            weights[name] = max(times)
        longest_ms = max(weights.values(), default=None)
        for name in sorted(set(names) - weights.keys()):
            if longest_ms is None:
                raise ValueError(f"wall-time profile: no measurements for VLEN {vlen}")
            weights[name] = longest_ms
            print(
                f"warning: no wall time for {name} at VLEN {vlen}, using {longest_ms} ms",
                file=sys.stderr,
            )
        return {name: weights[name] for name in names}
    weights = {name: cycle_weight(stage1 / f"{name}.S", vlen) for name in names}
    if profile.startswith(b"vlen,name,cycles,shard_weight,form_weight,source_weight"):
        return calibrated_shard_weights(weights, vlen, profile, one)
    measured = {}
    for line in profile.splitlines():
        row = json.loads(line)
        name = row["name"]
        if row["vlen"] == vlen and name in weights and row["verdict"] == "PASS":
            cycles = row["cycles"]
            if type(cycles) is not int or cycles <= 0 or name in measured:
                raise ValueError(
                    f"cycle profile: invalid or duplicate cycle count for {name}"
                )
            measured[name] = cycles
    if measured:
        total = sum(measured.values())
        estimate = sum(weights[name] for name in measured)
        for name, weight in weights.items():
            weights[name] = measured.get(name, max(1, weight * total // estimate))
    return weights


def selection_sha256(names: list[str], vlen: int) -> str:
    """Identify the complete selection before partitioning it among shards."""
    selection = json.dumps([vlen, sorted(names)], separators=(",", ":"))
    return hashlib.sha256(selection.encode()).hexdigest()


def select_shard(weights: dict[str, int], index: int, count: int) -> list[str]:
    """Assign the heaviest remaining test to the shard with the least work."""
    loads = [(0, k) for k in range(min(count, len(weights)))]
    selected = []
    for name in sorted(weights, key=lambda n: (-weights[n], n)):
        total, k = loads[0]
        if k == index - 1:
            selected.append(name)
        heapq.heapreplace(loads, (total + weights[name], k))
    return sorted(selected)


def run_tool(
    command: list[str], cwd: Path | None = None, timeout: int = 600
) -> subprocess.CompletedProcess[str]:
    """Run a command, capturing text output."""
    try:
        return subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(command, 1, "", str(exc))


def add_conversion_cases(source: Path, configs: list[Path]) -> None:
    """Record the whole tu,mu destination and check flags for each raw operand."""
    # The pinned generator reads fsew* for FP operands. These TOMLs encode
    # bit patterns in sew* (including distinct NaN payloads).
    code: list[str] = []
    case = 0
    for config in configs:
        with config.open("rb") as stream:
            form = tomllib.load(stream)
        narrow = form["name"] == "vfncvt.f.f.w"
        regs = 1 if narrow else 2
        for key, cases in form["tests"].items():
            width = int(key.removeprefix("sew"))
            sew = width // 2 if narrow else width
            # Both NaNs are quiet. Raw 2 widens exactly but narrows to
            # positive zero under RNE, accruing UF | NX. Reject new inputs
            # until their flag expectations have been specified.
            flags = {(1 << width) - 1: 0, (1 << width) - 2: 0, 2: 3 if narrow else 0}
            for (operand,) in cases:
                bits = int(operand, 0) if isinstance(operand, str) else operand
                case += 1
                code.extend(
                    (
                        f"vsetvli t0, zero, e8,m{regs},tu,mu",
                        "vid.v v8",
                        f"li t0, {0xA0 + case:#x}",
                        "vxor.vx v8, v8, t0",
                        f"vsetivli zero, 1, e{width},m1,tu,mu",
                        f"li t0, {bits:#x}",
                        "vmv.s.x v16, t0",
                        f"vsetivli zero, 1, e{sew},m1,tu,mu",
                        "csrwi frm, 0",
                        "csrwi fflags, 0",
                        f"{form['name']} v8, v16",
                        # Use a separate range from pspike's sequential check IDs.
                        f"  TEST_CASE({100000 + case}, t0, {flags[bits]:#x}, frflags t0)",
                        "la a0, resultdata",
                        f"vs{regs}r.v v8, (a0)",
                        # rs1 = v8, rs2 = (register count << 1) | check_vxsat.
                        f".word {(regs << 21) | (8 << 15) | 0x0B:#x}",
                    )
                )
    text = source.read_text()
    marker = "  TEST_CASE(2, x0, 0x0)"
    if text.count(marker) != 1:
        raise ValueError(f"{source}: missing generator check placeholder")
    source.write_text(text.replace(marker, "\n".join([*code, marker])))


def add_unmasked_bf16_case(source: Path) -> None:
    """Keep every masked case and give the last split an active result too."""
    # These splits use v0.t throughout. At VLEN 128 the narrowing
    # conversion requests two elements with both mask bits clear.
    # Replay the first setup without masking, before the original setup
    # reloads all operands. Spike supplies a separate result for each.
    text = source.read_text()
    start = text.index("# Generating tests for VL:")
    end = text.index("\n", text.index("\n.word ", start) + 1) + 1
    first = text[start:end]
    if first.count(", v0.t\n") != 1 or "Mask: true" not in first:
        raise ValueError(f"{source}: expected masked BF16 setup")
    active = first.replace(", v0.t\n", "\n").replace("Mask: true", "Mask: false")
    source.write_text(text[:start] + active + "\n" + text[start:])


def generate_form(
    stage1: Path, configs: list[Path], vlen: int, march: str, pattern: str = ".*"
) -> list[str]:
    """Give each instruction its own generator process and TestFloat state."""
    config = configs[0]
    if len(configs) > 1 and (
        config.stem not in {"vfncvt.f.f.w", "vfwcvt.f.f.v"}
        or {p.name for p in configs} != {config.name}
        or {p.parent.name for p in configs} != {"v", "zvfhmin"}
    ):
        raise ValueError(f"conflicting generator configs: {configs}")
    with tempfile.TemporaryDirectory(dir=stage1.parent) as scratch:
        temp = Path(scratch)
        config_dir = temp / "configs" / config.parent.name
        config_dir.mkdir(parents=True)
        (config_dir / config.name).symlink_to(config)
        result = run_tool(
            [
                str(SUITE_DIR / "build" / "generator"),
                "-VLEN",
                str(vlen),
                "-XLEN=64",
                "-split=10000",
                "-integer=0",
                f"-pattern={pattern}",
                "-testfloat3level=2",
                "-repeat=1",
                "-stage1output",
                str(stage1),
                "-configs",
                str(config_dir.parent),
                "-march",
                march,
            ],
            cwd=temp,
            timeout=1800,
        )
        if result.returncode:
            raise RuntimeError(
                f"{config.name}: generator failed:\n{result.stdout}{result.stderr}"
            )
        names = parse_makefrag((temp / "Makefrag").read_text())
    if names and len(configs) > 1:
        add_conversion_cases(stage1 / f"{config.stem.replace('.', '_')}-0.S", configs)
    for name in names:
        if name in {"vfncvtbf16_f_f_w-2", "vfwcvtbf16_f_f_v-2", "vfwmaccbf16_vf-9"}:
            add_unmasked_bf16_case(stage1 / f"{name}.S")
    return names


def generate_tests(
    workdir: Path,
    vlen: int,
    pattern: str,
    shard: tuple[int, int] | None = None,
    instruction_kind: str | None = None,
    *,
    rtl: bool = False,
    one: bool = False,
    jobs: int = 4,
    cycle_profile: Path | None = None,
    test_name: str | None = None,
) -> list[str]:
    """Generate one set of splits per matching form and retain the selection."""
    workdir = workdir.resolve()
    for stale in PIPELINE_DIRECTORIES:
        shutil.rmtree(workdir / stale, ignore_errors=True)
    (workdir / "Makefrag").unlink(missing_ok=True)
    stage1 = workdir / "stage1"
    stage1.mkdir(parents=True, exist_ok=True)
    march = RTL_MARCH if rtl else MARCH
    extensions = {"v", "zvfhmin", *march.split("_")[1:]}
    forms: dict[str, list[Path]] = defaultdict(list)
    for config in sorted((SUITE_DIR / "configs").glob("*/*.toml")):
        if config.parent.name not in extensions:
            continue
        form = config.stem.replace(".", "_")
        if test_name is not None and form != test_name.rpartition("-")[0]:
            continue
        if instruction_kind and instruction_class(form) != instruction_kind:
            continue
        forms[form].append(config)
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        groups = pool.map(
            lambda cs: generate_form(stage1, cs, vlen, march, pattern), forms.values()
        )
        names = sorted(n for group in groups for n in group)
    if len(set(names)) != len(names):
        raise ValueError("duplicate generated test name")
    selected = names if test_name is None else [n for n in names if n == test_name]
    if one:
        selected = one_per_form(selected, vlen)
    profile = cycle_profile.read_bytes() if cycle_profile is not None else b""
    identity = {
        "selection_count": len(selected),
        "selection_sha256": selection_sha256(selected, vlen),
        "profile_sha256": hashlib.sha256(profile).hexdigest(),
    }
    if shard:
        weights = shard_weights(stage1, selected, vlen, profile, one=one)
        selected = select_shard(weights, *shard)
    for name in set(names) - set(selected):
        (stage1 / f"{name}.S").unlink()
    continuation = " \\\n"
    (workdir / "Makefrag").write_text(
        "tests ="
        + continuation
        + "".join(f"  {name}{continuation}" for name in selected)
    )
    (workdir / "selection.json").write_text(json.dumps(identity, indent=2) + "\n")
    return sorted(selected)


def suite_include_args() -> list[str]:
    """Include path of the suite's own physical test environment and macros."""
    return [
        f"-I{SUITE_DIR / 'env' / 'riscv-test-env' / 'p'}",
        f"-I{SUITE_DIR / 'macros' / 'general'}",
    ]


def build_and_patch(workdir: Path, name: str, vlen: int, march: str = MARCH) -> str:
    """Build a stage-1 test and record its expected results with pspike.

    Returns an error message, or an empty string on success.
    """
    elf = workdir / "bin1" / name
    elf.parent.mkdir(exist_ok=True)
    patch = workdir / "patch" / f"{name}.patch"
    patch.parent.mkdir(exist_ok=True)
    build = run_tool(
        [
            f"{RISCV_PREFIX}gcc",
            f"-march={march}",
            "-mabi=lp64d",
            *GCC_OPTIONS,
            *suite_include_args(),
            "-T",
            str(SUITE_DIR / "env" / "riscv-test-env" / "p" / "link.ld"),
            str(workdir / "stage1" / f"{name}.S"),
            "-o",
            str(elf),
        ],
        timeout=300,
    )
    if build.returncode != 0:
        return f"stage-1 build failed: {build.stderr.strip()[-400:]}"
    run = run_tool(
        [
            str(SUITE_DIR / "build" / "pspike"),
            f"--isa={spike_isa(vlen, march)}",
            str(elf),
        ],
        timeout=300,
    )
    if run.returncode != 0:
        return f"pspike failed (exit {run.returncode}): {run.stderr.strip()[-400:]}"
    patch.write_text(run.stdout)
    return ""


def merge_stage2(workdir: Path) -> None:
    """Fold the recorded results into the stage-1 sources, giving stage 2."""
    (workdir / "stage2").mkdir(exist_ok=True)
    result = run_tool(
        [
            str(SUITE_DIR / "build" / "merger"),
            "-stage1output",
            f"{workdir / 'stage1'}/",
            "-stage2output",
            f"{workdir / 'stage2'}/",
            "-stage2patch",
            f"{workdir / 'patch'}/",
        ],
        cwd=workdir,
    )
    if result.returncode != 0:
        raise RuntimeError(f"merger failed:\n{result.stdout}{result.stderr}")


def run_on_spike(workdir: Path, name: str, vlen: int) -> VectorTestResult:
    """Build a stage-2 test with the suite's environment and run it on Spike."""
    elf = workdir / "bin2" / name
    elf.parent.mkdir(exist_ok=True)
    build = run_tool(
        [
            f"{RISCV_PREFIX}gcc",
            f"-march={MARCH}",
            "-mabi=lp64d",
            *GCC_OPTIONS,
            *suite_include_args(),
            "-T",
            str(SUITE_DIR / "env" / "riscv-test-env" / "p" / "link.ld"),
            str(workdir / "stage2" / f"{name}.S"),
            "-o",
            str(elf),
        ],
        timeout=300,
    )
    if build.returncode != 0:
        return VectorTestResult(
            name, False, f"stage-2 build failed: {build.stderr.strip()[-400:]}"
        )
    run = run_tool(["spike", f"--isa={spike_isa(vlen)}", str(elf)], timeout=300)
    if run.returncode != 0:
        return VectorTestResult(name, False, f"spike exit {run.returncode}")
    return VectorTestResult(name, True)


# Number of target instructions in each split of the four pinned forms.
# The last conversion and scalar MAC splits include an unmasked replay.
BF16_CASES = {
    "vfncvtbf16_f_f_w": (223, 223, 7),
    "vfwcvtbf16_f_f_v": (223, 223, 7),
    "vfwmaccbf16_vf": (600,) * 9 + (109,),
    "vfwmaccbf16_vv": (186, 186, 80),
}


def check_bf16_cases(path: Path, vlen: int) -> None:
    """Require an e16 operation and a complete merged result for every case."""
    form, split = path.stem.rsplit("-", 1)
    expected = BF16_CASES[form]
    code = path.read_text().split("RVTEST_CODE_END", 1)[0]
    cases = code.split("# -------------- TEST BEGIN")[1:]
    if int(split) >= len(expected) or len(cases) != expected[int(split)]:
        raise ValueError(f"{path.stem}: unexpected BF16 case count")
    mnemonic = re.escape(form.replace("_", "."))
    target = re.compile(
        rf"^li t0, (\d+)\nvsetvli t1, t0, e16,m(f?[124]),tu,mu\n{mnemonic} (v\d+), [^\n]+$",
        re.M,
    )
    load = re.compile(
        r"^\s*TEST_CASE\(\d+, t0, 0x[0-9a-f]+, ld t0, 0\(a0\); addi a0, a0, 8\)$",
        re.M,
    )
    active = False
    for index, case in enumerate(cases):
        match = target.search(case)
        if not match:
            raise ValueError(f"{path.stem} case {index}: missing BF16 operation")
        avl, lmul, dest = match.groups()
        active |= int(avl) > 0 and "v0.t" not in match[0]
        # Widening doubles EMUL. The generator saves at least one full
        # register, including the untouched part of fractional groups.
        narrow = form == "vfncvtbf16_f_f_w"
        sew = 16 if narrow else 32
        regs = 1 if lmul.startswith("f") else int(lmul) * (1 if narrow else 2)
        store = f"vsetvli t1, x0, e{sew},m{regs},tu,mu\nvse{sew}.v {dest}, (a0)"
        tail = case[match.end() :].split("# Generating tests for VL:", 1)[0]
        _, found, checks = tail.partition(store)
        if not found or len(load.findall(checks)) != regs * vlen // 64:
            raise ValueError(f"{path.stem} case {index}: incomplete BF16 result")
    if not active:
        raise ValueError(f"{path.stem}: no unmasked case with nonzero AVL")


def prepare(
    workdir: Path,
    vlen: int,
    pattern: str,
    shard: tuple[int, int] | None,
    jobs: int,
    instruction_kind: str | None = None,
    *,
    one: bool = False,
    rtl: bool = False,
    cycle_profile: Path | None = None,
    test_name: str | None = None,
) -> tuple[list[str], list[VectorTestResult]]:
    """Generate, patch and merge; return the test names and any failures."""
    workdir = workdir.resolve()
    names = generate_tests(
        workdir,
        vlen,
        pattern,
        shard,
        instruction_kind,
        rtl=rtl,
        one=one,
        jobs=jobs,
        cycle_profile=cycle_profile,
        test_name=test_name,
    )
    # After the selection, so that shard weights stay those of the generator.
    for name in names:
        if name.rsplit("-", 1)[0] in rvv_sum_operands.FORMS:
            rvv_sum_operands.rewrite(workdir / "stage1" / f"{name}.S", vlen, name)
    failures: list[VectorTestResult] = []
    march = RTL_MARCH if rtl else MARCH
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        errors = list(
            pool.map(lambda n: build_and_patch(workdir, n, vlen, march), names)
        )
    good = []
    for name, error in zip(names, errors, strict=True):
        if error:
            failures.append(VectorTestResult(name, False, error))
            (workdir / "stage1" / f"{name}.S").unlink()
        else:
            good.append(name)
    if good:
        try:
            merge_stage2(workdir)
            for name in good:
                if name.rsplit("-", 1)[0] in BF16_CASES:
                    check_bf16_cases(workdir / "stage2" / f"{name}.S", vlen)
        except (RuntimeError, ValueError) as exc:
            return [], failures + [VectorTestResult(n, False, str(exc)) for n in good]
    return good, failures


def run_spike_tests(
    workdir: Path,
    vlen: int,
    pattern: str,
    shard: tuple[int, int] | None = None,
    jobs: int = 4,
    instruction_kind: str | None = None,
    *,
    one: bool = False,
    cycle_profile: Path | None = None,
    test_name: str | None = None,
) -> list[VectorTestResult]:
    """Generate the selected tests and run each on Spike as the self-check."""
    workdir = workdir.resolve()
    names, results = prepare(
        workdir,
        vlen,
        pattern,
        shard,
        jobs,
        instruction_kind,
        one=one,
        cycle_profile=cycle_profile,
        test_name=test_name,
    )
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        results += list(pool.map(lambda n: run_on_spike(workdir, n, vlen), names))
    return results


def compile_for_frost(
    source: Path,
    vlen: int,
    output: Path = RISCV_TESTS_APP_DIR,
    ddr_bytes: int | None = None,
) -> str:
    """Build the three memory images and check all DDR allocations at link time."""
    output.mkdir(parents=True, exist_ok=True)
    flags = list(GCC_TEST_OPTIONS)
    if ddr_bytes is not None:
        flags.append(f"-Wl,--defsym=__frost_ddr_bytes={ddr_bytes}")
    result = run_tool(
        [
            "make",
            "-B",
            "images",
            f"TEST_SRC={source.resolve()}",
            "MEM_CONFIG=ddr",
            "ENV=p",
            f"ARCH={RTL_MARCH}",
            f"OUTPUT_DIR={output.resolve()}",
            f"EXTRA_INCLUDES=-I{SUITE_DIR / 'macros' / 'general'}",
            f"TEST_CFLAGS={' '.join(flags)}",
        ],
        cwd=RISCV_TESTS_APP_DIR,
        timeout=300,
    )
    if result.returncode:
        limit = f" ({ddr_bytes} DDR bytes)" if ddr_bytes is not None else ""
        return f"image build failed{limit}: {result.stderr.strip()[-1500:]}"
    return ""


def result_record(
    result: VectorTestResult, simulator: str, vlen: int, identity: dict[str, str]
) -> dict[str, object]:
    """Describe one selected program, including failures before simulation."""
    return {
        "name": result.name,
        "class": instruction_class(result.name),
        "vlen": vlen,
        "simulator": simulator,
        "image_sha256": result.image_sha256,
        "verdict": "PASS" if result.passed else "FAIL",
        "cycles": result.cycles,
        "wall_seconds": result.wall_seconds,
        "assertions_armed": result.assertions_armed,
        "message": result.message,
        "selection_sha256": identity["selection_sha256"],
        "profile_sha256": identity["profile_sha256"],
    }


def merge_results(inputs: list[Path], output: Path) -> int:
    """Verify the union of shards before publishing their complete result set."""
    if output.resolve() in {path.resolve() for path in inputs}:
        raise ValueError("use a separate output file for the merged results")
    rows = {}
    identity = None
    for path in inputs:
        with path.open() as stream:
            for number, line in enumerate(stream, 1):
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError(f"{path}:{number}: expected a result object")
                width = row.get("vlen")
                backend = row.get("simulator")
                selection = row.get("selection_sha256")
                profile = row.get("profile_sha256")
                if (
                    type(width) is not int
                    or width not in SUPPORTED_VLENS
                    or backend not in ("native", "verilator")
                    or not all(
                        isinstance(h, str) and re.fullmatch("[0-9a-f]{64}", h)
                        for h in (selection, profile)
                    )
                ):
                    raise ValueError(
                        f"{path}:{number}: missing or invalid result identity"
                    )
                current = (width, backend, selection, profile)
                if identity is not None and current != identity:
                    raise ValueError(
                        f"{path}:{number}: VLEN, simulator, selection or cycle profile differs"
                    )
                identity = current
                name = row.get("name")
                if (
                    not isinstance(name, str)
                    or not name
                    or row.get("verdict") not in ("PASS", "FAIL")
                ):
                    raise ValueError(f"{path}:{number}: invalid name or verdict")
                if name in rows:
                    raise ValueError(f"{path}:{number}: duplicate test {name}")
                rows[name] = row
            if stream.tell() == 0:
                raise ValueError(f"{path}: empty results")
    if identity is None or selection_sha256(list(rows), identity[0]) != identity[2]:
        raise ValueError("result names do not cover the complete selection")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        temp = Path(directory) / "results.jsonl"
        with temp.open("w") as stream_out:
            for name in sorted(rows):
                print(json.dumps(rows[name]), file=stream_out)
        temp.replace(output)
    failures = sum(row["verdict"] == "FAIL" for row in rows.values())
    print(f"Merged {len(rows)} results, {failures} failed")
    return int(bool(failures))


def run_rtl_tests(
    workdir: Path,
    vlen: int,
    pattern: str,
    shard: tuple[int, int] | None = None,
    max_cycles: str = DEFAULT_RTL_MAX_CYCLES,
    jobs: int = 4,
    instruction_kind: str | None = None,
    *,
    simulator: str = "verilator",
    rtl_jobs: int = 1,
    sim_threads: int = 1,
    prebuilt_sim: Path | None = None,
    ddr_bytes: int = DEFAULT_DDR_BYTES,
    one: bool = False,
    results_jsonl: Path | None = None,
    cycle_profile: Path | None = None,
    test_name: str | None = None,
) -> list[VectorTestResult]:
    """Prepare isolated images, build the model once and run independent processes."""
    workdir = workdir.resolve()
    results: list[VectorTestResult] = []
    images = workdir / "images"
    if results_jsonl:
        results_jsonl.unlink(missing_ok=True)
    model = VectorSimulator(simulator, vlen, ddr_bytes, int(max_cycles))
    if prebuilt_sim:
        model.use_native(prebuilt_sim)
    names, failures = prepare(
        workdir,
        vlen,
        pattern,
        shard,
        jobs,
        instruction_kind,
        rtl=True,
        one=one,
        cycle_profile=cycle_profile,
        test_name=test_name,
    )
    if results_jsonl:
        results_jsonl.parent.mkdir(parents=True, exist_ok=True)
    identity = json.loads((workdir / "selection.json").read_text())
    with (
        results_jsonl.open("w", buffering=1)
        if results_jsonl
        else nullcontext() as stream
    ):

        def record(result: VectorTestResult) -> None:
            results.append(result)
            if stream:
                print(
                    json.dumps(result_record(result, simulator, vlen, identity)),
                    file=stream,
                )

        for failure in failures:
            record(failure)
        ready = []
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            builds = {
                pool.submit(
                    compile_for_frost,
                    workdir / "stage2" / f"{name}.S",
                    vlen,
                    images / name,
                    ddr_bytes,
                ): name
                for name in names
            }
            for task in as_completed(builds):
                name = builds[task]
                error = task.result()
                if error:
                    record(VectorTestResult(name, False, error))
                else:
                    ready.append(name)
        if ready and not prebuilt_sim:
            try:
                model.build(workdir / f"{simulator}-v{vlen}", sim_threads)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                for name in ready:
                    record(
                        VectorTestResult(
                            name,
                            False,
                            str(exc),
                            image_sha256=image_hash(images / name),
                        )
                    )
                return results
        with ThreadPoolExecutor(max_workers=rtl_jobs) as pool:
            runs = {
                pool.submit(model.run, images / name): name for name in sorted(ready)
            }
            for simulation in as_completed(runs):
                try:
                    result = simulation.result()
                except (OSError, ValueError, KeyError) as exc:
                    result = VectorTestResult(runs[simulation], False, str(exc))
                record(result)
    return results


def report(results: list[VectorTestResult]) -> int:
    """Print per-test lines and a summary; return the process exit status."""
    for result in sorted(results, key=lambda r: r.name):
        line = f"  {result.name:40s} {'PASS' if result.passed else 'FAIL'}"
        if result.message:
            line += f"  ({result.message.splitlines()[0] if result.message else ''})"
        print(line, flush=True)
    failed = [r for r in results if not r.passed]
    print(f"{len(results) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed or not results else 0


# =============================================================================
# Pytest integration
# =============================================================================

needs_suite = pytest.mark.skipif(
    not suite_available(),
    reason=(
        f"riscv-vector-tests is not in this image ({SUITE_DIR}); rebuild the image "
        "from the repository Dockerfile"
    ),
)


class TestHelpers:
    """Selection helpers; they need no tools."""

    def test_parse_makefrag(self) -> None:
        """The generator's Makefrag lists one test per line."""
        assert parse_makefrag("tests = \\\n  a-0 \\\n  b-1 \\\n") == ["a-0", "b-1"]

    def test_duplicate_makefrag_rejected(self) -> None:
        """A duplicate entry must fail the run even if the assembly file exists."""
        with pytest.raises(ValueError, match="duplicate"):
            parse_makefrag("tests =\n a-0\n a-0\n")

    def test_shards_partition_the_tests(self) -> None:
        """Every test lands in exactly one shard."""
        names = {f"t{i}": i + 1 for i in range(23)}
        shards = [select_shard(names, k, 5) for k in range(1, 6)]
        assert sorted(sum(shards, [])) == sorted(names)
        assert select_shard(names, 10**9, 10**9) == []

    def test_bad_shard_rejected(self) -> None:
        """K must lie in 1..N."""
        with pytest.raises(argparse.ArgumentTypeError):
            parse_shard("0/4")
        with pytest.raises(argparse.ArgumentTypeError):
            parse_shard("5/4")


AVERAGING_SUBTRACTIONS = {
    f"{op}_{operand}_{geometry}"
    for op in ("vasub", "vasubu")
    for operand in ("vv", "vx")
    for geometry in ("wide", "fractional")
}

SIGNED_CLIPS = {
    f"vnclip_{operand}_{geometry}"
    for operand in ("wi", "wv", "wx")
    for geometry in ("wide", "fractional")
}

UNSIGNED_SATURATION = {
    f"{form}_{geometry}"
    for form in ("vsaddu_vi", "vsaddu_vv", "vsaddu_vx", "vssubu_vv", "vssubu_vx")
    for geometry in ("wide", "fractional")
}

MULTIPLY_SHIFT = {
    f"{form}_{geometry}"
    for form in ("vsmul_vv", "vsmul_vx", "vssra_vi", "vssra_vv", "vssra_vx")
    for geometry in ("wide", "fractional")
}


def test_integer_corner_dispatch(tmp_path: Path) -> None:
    """Exercise the dispatch selector and audit every (VLEN, stem) exactly once."""
    import yaml  # type: ignore[import-untyped]

    from ci_matrix import WORKFLOW
    import test_rvv_ci

    workflow = yaml.safe_load(WORKFLOW.read_text())
    option = workflow[True]["workflow_dispatch"]["inputs"]["integer_corners"]
    assert option["type"] == "boolean" and option["default"] is False
    test_rvv_ci.test_ci_job_scope(
        tmp_path,
        "workflow_dispatch",
        {"integer_corners": True},
        (),
        test_rvv_ci.VECTOR_JOBS,
    )
    jobs = workflow["jobs"]
    select = next(s for s in jobs["build-docker"]["steps"] if s.get("id") == "rvv")
    assert select["env"]["INTEGER_CORNERS"] == "${{ inputs.integer_corners }}"
    output = tmp_path / "matrix"
    subprocess.run(
        ["bash", "-eu", "-c", select["run"]],
        env={
            **os.environ,
            "INTEGER_CORNERS": "true",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_RUN_NUMBER": "1",
            "CAMPAIGN": "rotation",
            "SLICE": "",
            "GITHUB_OUTPUT": str(output),
        },
        cwd=REPO_ROOT,
        check=True,
    )
    key, data = output.read_text().split("=", 1)
    assert key == "matrix"
    rows = json.loads(data)["include"]
    assert all(r["mode"] == "corners" and r["tests"] for r in rows)
    expected_shards = {
        "averaging-subtract": AVERAGING_SUBTRACTIONS,
        "signed-clip": SIGNED_CLIPS,
        "unsigned-saturation": UNSIGNED_SATURATION,
        "multiply-shift": MULTIPLY_SHIFT,
    }
    assert Counter((r["vlen"], r["part"]) for r in rows) == Counter(
        (width, part) for width in SUPPORTED_VLENS for part in expected_shards
    )
    job = jobs["test-rvv"]
    steps = job["steps"]
    run_at = next(i for i, step in enumerate(steps) if step.get("id") == "programs")
    setup = sum(step["timeout-minutes"] for step in steps[:run_at])
    for row in rows:
        assert 0 < row["step_minutes"]
        assert row["job_minutes"] == setup + row["step_minutes"] + 5 <= 360
        assert set(row["tests"].split()) == expected_shards[row["part"]]

    from ci_sim_plan import plan

    models, consumers = plan(False, rows, event="workflow_dispatch")
    assert not models
    assert consumers == {
        "test-rvv": {
            str(width): {"shared": [], "local": []} for width in SUPPORTED_VLENS
        }
    }
    selected = [(r["vlen"], name) for r in rows for name in r["tests"].split()]
    all_names = {name for names in expected_shards.values() for name in names}
    expected = Counter((width, name) for width in SUPPORTED_VLENS for name in all_names)

    def check_union(actual: list[tuple[int, str]]) -> None:
        assert Counter(actual) == expected, "missing or repeated integer corner"

    check_union(selected)
    for i, identity in enumerate(selected):
        for broken in (selected[:i] + selected[i + 1 :], selected + [identity]):
            with pytest.raises(
                AssertionError, match="missing or repeated integer corner"
            ):
                check_union(broken)
    assert job["env"]["CORNER_TESTS"] == "${{ matrix.tests }}"
    checkout = "sw/apps/riscv_tests/riscv-tests"
    assert any(
        f"git submodule update --init --recursive {checkout}"
        in " ".join(s.get("run", "").replace("\\\n", "").split())
        or (
            s.get("uses") == "./.github/actions/submodules"
            and checkout in s["with"].get("recursive", "").split()
        )
        for s in steps
    )
    run = steps[run_at]["run"]
    assert 'if [[ "$MODE" == corners ]]' in run
    assert 'FROST_VERILATOR_EXTRA_ARGS="-GVECTOR=1 -GVLEN=$VLEN"' in run
    assert "FROST_COCOTB_MEM_CONFIG=ddr" in run
    assert run.index("make -C tests clean") < run.index(
        'python3 tests/test_vector_integer_corners.py --rtl --vlen "$VLEN"'
    )
    assert '--test "${names[@]}"' in run and "--resume --negative-control" in run
    assert DEFAULT_RTL_MAX_CYCLES == "20000000"


def test_integer_corner_filter() -> None:
    """The complete corpus remains available and the filter accepts only exact stems."""
    import test_vector_integer_corners as corners

    assert len(corners.programs()) == 80
    assert set(corners.programs(sorted(SIGNED_CLIPS))) == SIGNED_CLIPS
    with pytest.raises(ValueError, match="unknown"):
        corners.programs(["vnclip_wi"])
    with pytest.raises(ValueError, match="duplicate"):
        corners.programs(["vnclip_wi_wide"] * 2)
    assert (
        set(corners.programs(sorted(AVERAGING_SUBTRACTIONS))) == AVERAGING_SUBTRACTIONS
    )
    with pytest.raises(ValueError, match="unknown"):
        corners.programs(["vasub_vv"])
    with pytest.raises(ValueError, match="duplicate"):
        corners.programs(["vasub_vv_wide"] * 2)
    assert set(corners.programs(sorted(UNSIGNED_SATURATION))) == UNSIGNED_SATURATION
    with pytest.raises(ValueError, match="unknown"):
        corners.programs(["vsaddu_vi"])
    with pytest.raises(ValueError, match="duplicate"):
        corners.programs(["vssubu_vx_fractional"] * 2)
    assert set(corners.programs(sorted(MULTIPLY_SHIFT))) == MULTIPLY_SHIFT
    with pytest.raises(ValueError, match="unknown"):
        corners.programs(["vssra_vi"])
    with pytest.raises(ValueError, match="duplicate"):
        corners.programs(["vsmul_vx_fractional"] * 2)


@needs_suite
@pytest.mark.parametrize("vlen", SUPPORTED_VLENS)
def test_integer_corner_references(tmp_path: Path, vlen: int) -> None:
    """Check merged Spike data for a rounding tie, inactive lanes and vxsat."""
    import test_vector_integer_corners as corners

    names = sorted(AVERAGING_SUBTRACTIONS)
    assert corners.prepare(tmp_path, vlen, names) == names
    assert sorted(p.stem for p in (tmp_path / "stage2").glob("*.S")) == names
    for name in names:
        path = tmp_path / "stage2" / f"{name}.S"
        text = path.read_text()
        cases = text.split("vs1r.v v24, (a0)\n")[1:]
        assert len(cases) == 96
        assert text.count("csrr t0, vxsat)") == text.count("0x0, csrr t0, vxsat)") == 96
        # Pair 2 subtracts zero from all ones. At the tie, RNU/RNE
        # round up and RDN/ROD keep the odd lower result.
        size = 1 if name.endswith("_fractional") else 8
        half = (1 << (8 * size - 1)) if name.startswith("vasubu_") else 0
        for mode in range(4):
            value = (half - int(mode >= 2)) % (1 << (8 * size))
            for masked in (0, 1):
                expected = bytearray([0xA5] * (vlen // 8))
                for lane in range(0, vlen // 64, 1 + masked):
                    expected[lane * size : (lane + 1) * size] = value.to_bytes(
                        size, "little"
                    )
                case = cases[mode * 24 + masked * 12 + 2]
                words = re.findall(r"t0, (0x[0-9a-f]+), ld t0,", case)
                assert (
                    b"".join(int(w, 16).to_bytes(8, "little") for w in words)
                    == expected
                )


@needs_suite
@pytest.mark.parametrize("vlen", SUPPORTED_VLENS)
@pytest.mark.parametrize("name", sorted(UNSIGNED_SATURATION))
def test_integer_corner_unsigned_saturation(
    tmp_path: Path, vlen: int, name: str
) -> None:
    """Check all 96 Spike results against unsigned arithmetic with clamping."""
    _check_single_width_program(tmp_path, vlen, name)


@needs_suite
@pytest.mark.parametrize("vlen", SUPPORTED_VLENS)
@pytest.mark.parametrize("name", sorted(MULTIPLY_SHIFT))
def test_integer_corner_multiply_shift(tmp_path: Path, vlen: int, name: str) -> None:
    """Compare all 96 vsmul or vssra results with exact signed arithmetic."""
    _check_single_width_program(tmp_path, vlen, name)


def _multiply_shift_result(
    form: str, sew: int, a: int, b: int, mode: int
) -> tuple[int, int]:
    """Return the rounded lane bits and vxsat from an exact rational result."""
    from fractions import Fraction
    from math import floor

    high = 1 << (sew - 1)
    if a >= high:
        a -= 2 * high
    if form.startswith("vsmul."):
        if b >= high:
            b -= 2 * high
        exact = Fraction(a * b, high)
    else:
        # At e64 the five-bit immediate reaches 31, while vv and vx reach 63.
        shift = (b & 31 if form == "vssra.vi" else b) % sew
        exact = Fraction(a, 1 << shift)
    lower = floor(exact)
    rounded = (
        floor(exact + Fraction(1, 2)),  # RNU
        round(exact),  # RNE
        lower,  # RDN
        lower | int(exact != lower),  # ROD
    )[mode]
    # Only minimum times minimum saturates. Lane zero is always active.
    if rounded == high:
        return high - 1, 1
    return rounded % (2 * high), 0


def _check_single_width_program(tmp_path: Path, vlen: int, name: str) -> None:
    """Check both mask states and every rounding mode, then run the merged file."""
    import test_vector_integer_corners as corners

    assert corners.prepare(tmp_path, vlen, [name]) == [name]
    (path,) = (tmp_path / "stage2").glob("*.S")
    assert path.stem == name
    (row,) = json.loads((tmp_path / "manifest.json").read_text())
    form = name.rsplit("_", 1)[0].replace("_", ".")
    fractional = name.endswith("_fractional")
    sew = 8 if fractional else 64
    assert (row["name"], row["form"], row["vlen"]) == (name, form, vlen)
    assert (row["sew"], row["lmul"]) == (sew, "mf8" if fractional else "m1")
    assert f"_zvl{vlen}b_" in row["spike_isa"]
    text = path.read_text()
    cases = text.split("vs1r.v v24, (a0)\n")[1:]
    assert len(cases) == row["cases"] == 96

    # Use the boundary inputs at SEW independently of the generator's
    # encoded operands. The last pair wraps to (1, 1) before arithmetic.
    high = 1 << (sew - 1)
    limit = (1 << sew) - 1
    pairs = [
        (high, high),
        (high, limit),
        (limit, 0),
        (limit, sew - 1),
        (3, 1),
        (1, 1),
        (0, 1),
        (high - 1, 1),
        (0, limit),
        (high, 1),
        (limit, 1),
        (1, 1),
    ]
    size = sew // 8
    for index, case in enumerate(cases):
        a, b = pairs[index % 12]
        if form.startswith(("vsmul.", "vssra.")):
            value, sat = _multiply_shift_result(form, sew, a, b, index // 24)
        else:
            if form == "vsaddu.vi":
                # Sign-extend the five-bit immediate, then interpret it as unsigned.
                b = ((b & 15) - (b & 16)) & limit
            raw = a - b if form.startswith("vssubu.") else a + b
            value = min(limit, max(0, raw))
            sat = int(value != raw)
        # Both geometries have VLEN/64 lanes. Mask 0x55 leaves odd lanes
        # unchanged, and the fractional tail retains the same preload.
        even = value.to_bytes(size, "little")
        odd = b"\xa5" * size if index // 12 % 2 else even
        expected = ((even + odd) * (vlen // 128)).ljust(vlen // 8, b"\xa5")
        words = re.findall(r"t0, (0x[0-9a-f]+), ld t0,", case)
        actual = b"".join(int(w, 16).to_bytes(8, "little") for w in words)
        assert actual == expected, f"v24 case {index}"
        assert f"t0, {sat:#x}, csrr t0, vxsat)" in case, f"vxsat case {index}"
    result = run_on_spike(tmp_path, name, vlen)
    assert result.passed, result.message
    for check, replacement in (
        ("ld t0, 0(a0)", "nop"),
        ("csrr t0, vxsat", "nop"),
        (", v0.t", ""),
    ):
        path.write_text(text.replace(check, replacement, 1))
        with pytest.raises(ValueError, match="incomplete Spike checks"):
            corners.check_single_width(path, form, fractional, vlen)


@needs_suite
@pytest.mark.parametrize("vlen", SUPPORTED_VLENS)
@pytest.mark.parametrize("name", sorted(SIGNED_CLIPS))
def test_integer_corner_signed_clip(tmp_path: Path, vlen: int, name: str) -> None:
    """Check all 96 Spike results against the signed limits and rounding ties."""
    import test_vector_integer_corners as corners

    assert corners.prepare(tmp_path, vlen, [name]) == [name]
    (path,) = (tmp_path / "stage2").glob("*.S")
    assert path.stem == name
    (row,) = json.loads((tmp_path / "manifest.json").read_text())
    fractional = name.endswith("_fractional")
    sew = 8 if fractional else 32
    size = sew // 8
    lanes = vlen // (64 if fractional else sew)
    assert row["form"] == name.rsplit("_", 1)[0].replace("_", ".")
    assert (row["sew"], row["source_eew"]) == (sew, 2 * sew)
    assert row["vlen"] == vlen and f"_zvl{vlen}b_" in row["spike_isa"]
    text = path.read_text()
    assert text.count(f"vl{1 if fractional else 2}re8.v v8, (a0)") == 96
    cases = text.split("vs1r.v v24, (a0)\n")[1:]
    assert len(cases) == row["cases"] == 96

    # The second pair shifts the minimum by 63 in .wv/.wx at e32.
    # The five-bit immediate instead shifts by 31 and still saturates.
    minimum = -(1 << (sew - 1))
    maximum = -minimum - 1
    for mode in range(4):
        up = mode in (0, 1)  # RNU and RNE round 1.5 to 2.
        # (signed lane, vxsat) in operand-pair order. The last two
        # pairs distinguish rounding into saturation from clipping.
        expected = [
            (minimum, 1),
            (minimum, 1) if name == "vnclip_wi_wide" else (-1, 0),
            (-1, 0),
            (0 if up else -1, 0),
            (2 if up else 1, 0),
            (int(mode in (0, 3)), 0),
            (0, 0),
            ((maximum >> 1) + int(up), 0),
            (0, 0),
            (minimum, 1),
            (maximum, int(up)),
            (maximum, 1),
        ]
        for masked in (False, True):
            for pair, (lane, sat) in enumerate(expected):
                index = mode * 24 + int(masked) * 12 + pair
                case = cases[index]
                # Tail and odd masked lanes must retain the preloaded bytes.
                dest = bytearray([0xA5] * (vlen // 8))
                for i in range(0, lanes, 2 if masked else 1):
                    dest[i * size : (i + 1) * size] = lane.to_bytes(
                        size, "little", signed=True
                    )
                words = re.findall(r"t0, (0x[0-9a-f]+), ld t0,", case)
                actual = b"".join(int(w, 16).to_bytes(8, "little") for w in words)
                assert actual == dest, f"v24 case {index}"
                assert f"t0, {sat:#x}, csrr t0, vxsat)" in case, f"vxsat case {index}"
    result = run_on_spike(tmp_path, name, vlen)
    assert result.passed, result.message
    # Dropping either comparison must fail before the program can reach RTL.
    for check in ("ld t0, 0(a0)", "csrr t0, vxsat"):
        path.write_text(text.replace(check, "nop", 1))
        with pytest.raises(ValueError, match="incomplete Spike checks"):
            corners.check_signed_clips(path, row["form"], fractional, vlen)


@needs_suite
@pytest.mark.parametrize("vlen", SUPPORTED_VLENS)
def test_bf16_rtl_selection(tmp_path: Path, vlen: int) -> None:
    """Check all generated BF16 splits and reject missing instructions or results."""
    names, errors = prepare(tmp_path, vlen, "bf16", None, 4, rtl=True)
    assert not errors, errors
    assert len(names) == 19
    assert set(names) == {
        f"{form}-{i}" for form, counts in BF16_CASES.items() for i in range(len(counts))
    }
    assert len(one_per_form(names, vlen)) == 4
    # The first operation reuses the first masked case's data. Forcing
    # the original mask on it must remove the only unmasked result.
    path = tmp_path / "stage2" / "vfncvtbf16_f_f_w-2.S"
    text = path.read_text()
    path.write_text(
        re.sub(r"^(vfncvtbf16\.f\.f\.w .+)$", r"\1, v0.t", text, count=1, flags=re.M)
    )
    with pytest.raises(ValueError, match="no unmasked case"):
        check_bf16_cases(path, vlen)
    for token, reason in (
        ("\nvfncvtbf16.f.f.w ", "missing BF16 operation"),
        ("\nvse16.v ", "incomplete BF16 result"),
        ("ld t0, 0(a0)", "incomplete BF16 result"),
    ):
        path.write_text(text.replace(token, "nop", 1))
        with pytest.raises(ValueError, match=reason):
            check_bf16_cases(path, vlen)


@needs_suite
@pytest.mark.slow
@pytest.mark.parametrize("vlen", SUPPORTED_VLENS)
def test_complete_rtl_inventory(tmp_path: Path, vlen: int) -> None:
    """Check split counts, unique names and rotation weights against the suite."""
    names = generate_tests(tmp_path, vlen, ".*", rtl=True)
    assert len(names) == len(set(names)) == 3036
    assert Counter(map(instruction_class, names)) == {
        "float": 1262,
        "integer": 1043,
        "load-store": 487,
        "mask-permute-reduce": 163,
        "bitmanip": 63,
        "crypto": 18,
    }
    # Verify the pinned slice plan against the generator's actual inputs.
    import rvv_ci

    forms = one_per_form(names, vlen)
    assert len(forms) == 669
    weights = shard_weights(tmp_path / "stage1", forms, vlen, b"", one=True)
    assert weights == rvv_ci.rotation_source_weights(vlen)
    for index in range(rvv_ci.SLICES):
        assert select_shard(weights, index + 1, rvv_ci.SLICES) == rvv_ci.rotation_names(
            vlen, str(index)
        )


@needs_suite
@pytest.mark.parametrize("vlen", SUPPORTED_VLENS)
def test_conversion_operands(tmp_path: Path, vlen: int) -> None:
    """Check raw inputs, explicit flags and every byte recorded by pspike."""
    names, failures = prepare(
        tmp_path, vlen, r"^vf(ncvt\.f\.f\.w|wcvt\.f\.f\.v)$", None, 2, rtl=True
    )
    assert not failures
    assert len(names) == len(set(names)) == 8
    for name, widths in (("vfncvt_f_f_w-0", (32, 64)), ("vfwcvt_f_f_v-0", (16, 32))):
        # The unmodified configs generate identical TestFloat data for every
        # split. Preserve that data in addition to the explicit raw operands.
        stem = name.removesuffix("-0")
        splits = [n for n in names if n.startswith(stem + "-")]
        for extension in ("v", "zvfhmin"):
            config = (
                SUITE_DIR / "configs" / extension / f"{stem.replace('_', '.')}.toml"
            )
            assert (
                sorted(generate_form(tmp_path / extension, [config], vlen, RTL_MARCH))
                == splits
            )
        for split in splits:
            expected = (tmp_path / "v" / f"{split}.S").read_text()
            assert (tmp_path / "zvfhmin" / f"{split}.S").read_text() == expected
            combined = (tmp_path / "stage1" / f"{split}.S").read_text()
            prefix, marker, suffix = expected.partition("  TEST_CASE(2, x0, 0x0)")
            assert (
                marker
                and combined.startswith(prefix)
                and combined.endswith(marker + suffix)
            )
        source_path = tmp_path / "stage2" / f"{name}.S"
        source = source_path.read_text()
        narrow = name == "vfncvt_f_f_w-0"
        regs = 1 if narrow else 2
        store = f"vs{regs}r.v v8, (a0)"
        assert source.count(store) == 6
        assert ".word 0x24000b" not in source and ".word 0x44000b" not in source
        for width in widths:
            for operand in ((1 << width) - 1, (1 << width) - 2, 2):
                start = f"vsetivli zero, 1, e{width},m1,tu,mu\nli t0, {operand:#x}\n"
                assert source.count(start) == 1
                setup, body = source.split(start)
                init = re.search(
                    rf"vsetvli t0, zero, e8,m{regs},tu,mu\nvid.v v8\n"
                    r"li t0, (0x[0-9a-f]+)\nvxor.vx v8, v8, t0\n$",
                    setup,
                )
                assert init
                seed = int(init[1], 0)
                before, checks = body.split(store, 1)
                assert "csrwi frm, 0\ncsrwi fflags, 0\n" in before
                want_flags = 3 if narrow and operand == 2 else 0
                assert f", t0, {want_flags:#x}, frflags t0)" in before
                words = re.findall(
                    r"TEST_CASE\(\d+, t0, (0x[0-9a-f]+), ld t0, 0\(a0\)",
                    checks.lstrip().split("\n\n", 1)[0],
                )
                image = b"".join(int(w, 16).to_bytes(8, "little") for w in words)
                size = width // 16 if narrow else width // 4
                # Canonical quiet NaNs, or raw 2 (2^-23 in H, 2^-148 in S).
                value = {2: 0x7E00, 4: 0x7FC00000, 8: 0x7FF8000000000000}[size]
                if operand == 2:
                    value = 0 if narrow else {16: 104 << 23, 32: 875 << 52}[width]
                tail = bytes(i ^ seed for i in range(size, regs * vlen // 8))
                assert image == value.to_bytes(size, "little") + tail
        result = run_on_spike(tmp_path, name, vlen)
        assert result.passed, result.message
        # Mutate only the merged replay, after pspike has supplied the goldens.
        # Lose UF|NX on the first tiny input or corrupt the undisturbed v9.
        if narrow:
            first_tiny = source.index("li t0, 0x2\nvmv.s.x v16, t0")
            op = "vfncvt.f.f.w v8, v16"
            faulty = source[:first_tiny] + source[first_tiny:].replace(
                op, op + "\ncsrwi fflags, 0", 1
            )
        else:
            faulty = source.replace(store, "vmv.s.x v9, zero\n" + store, 1)
        source_path.write_text(faulty)
        broken = run_on_spike(tmp_path, name, vlen)
        assert not broken.passed and broken.message.startswith("spike exit"), broken


def _exact_add(a: int, b: int, width: int, rm: int) -> tuple[int, int]:
    """IEEE addition of two bit patterns with RISC-V flags, from integers."""
    exponent_bits, fraction_bits = rvv_sum_operands.FORMATS[width]
    sign_bit = 1 << (width - 1)
    all_ones = (1 << exponent_bits) - 1
    infinite = all_ones << fraction_bits
    canonical = infinite | 1 << (fraction_bits - 1)
    fields = [
        ((x >> fraction_bits) & all_ones, x & ((1 << fraction_bits) - 1))
        for x in (a, b)
    ]
    nans = [f for e, f in fields if e == all_ones and f]
    if nans:
        signaling = any(not f >> (fraction_bits - 1) for f in nans)
        return canonical, 0x10 if signaling else 0
    if all_ones in (fields[0][0], fields[1][0]):
        if fields[0][0] == fields[1][0] and (a ^ b) & sign_bit:
            return canonical, 0x10
        return (a if fields[0][0] == all_ones else b), 0
    total = 0  # in units of the smallest subnormal
    for x, (e, f) in zip((a, b), fields, strict=True):
        magnitude = (f | (e > 0) << fraction_bits) << max(e - 1, 0)
        total += -magnitude if x & sign_bit else magnitude
    if not total:  # an exact zero sum
        if (a ^ b) & sign_bit:
            return (sign_bit if rm == 2 else 0), 0
        return a & sign_bit, 0
    negative = total < 0
    shift = max(abs(total).bit_length() - fraction_bits - 1, 0)
    kept, rest = abs(total) >> shift, abs(total) & ((1 << shift) - 1)
    if rest:
        half = 1 << (shift - 1)
        kept += [
            rest > half or (rest == half and kept & 1),  # RNE
            False,  # RTZ
            negative,  # RDN
            not negative,  # RUP
            rest >= half,  # RMM
        ][rm]
    if kept >> (fraction_bits + 1):
        kept, shift = kept >> 1, shift + 1
    exponent = shift + 1 if kept >> fraction_bits else 0
    sign = sign_bit if negative else 0
    if exponent >= all_ones:
        away = rm in (0, 4) or rm == (2 if negative else 3)
        return sign | (infinite if away else infinite - 1), 0x05
    fraction = kept & ((1 << fraction_bits) - 1)
    return sign | exponent << fraction_bits | fraction, 0x01 if rest else 0


def _sum_leaves(
    seed: int, elements: list[int], sew: int, dw: int
) -> tuple[list[int], int]:
    """Return the seed and the widened elements, and the widening's flags."""
    values, flags = [seed], 0
    exponent_bits, fraction_bits = rvv_sum_operands.FORMATS[sew]
    all_ones = (1 << exponent_bits) - 1
    for x in elements:
        if sew != dw:
            sign, e, f = x >> (sew - 1), (x >> fraction_bits) & all_ones, x
            f &= (1 << fraction_bits) - 1
            if e == all_ones and f:
                flags |= 0 if f >> (fraction_bits - 1) else 0x10
                wide_exponent, wide_fraction = rvv_sum_operands.FORMATS[dw]
                x = ((1 << wide_exponent) - 1) << wide_fraction
                x |= 1 << (wide_fraction - 1)
            elif e == all_ones:
                x = rvv_sum_operands.infinity(sign, dw)
            else:
                magnitude = (f | (e > 0) << fraction_bits) << max(e - 1, 0)
                smallest = 2 - (1 << (exponent_bits - 1)) - fraction_bits
                x = rvv_sum_operands.encode(magnitude, smallest, dw)
                x |= sign << (dw - 1)
        values.append(x)
    return values, flags


def _every_tree(values: list[int], width: int, rm: int) -> set[tuple[int, int]]:
    """Every (value, flags) that some binary tree over the values can give."""

    @cache
    def solve(mask: int) -> frozenset[tuple[int, int]]:
        if not mask & (mask - 1):
            return frozenset({(values[mask.bit_length() - 1], 0)})
        low, part, results = mask & -mask, (mask - 1) & mask, set()
        while part:
            if part & low:  # each split once
                for x, fx in solve(part):
                    for y, fy in solve(mask ^ part):
                        value, flags = _exact_add(x, y, width, rm)
                        results.add((value, fx | fy | flags))
            part = (part - 1) & mask
        return frozenset(results)

    return set(solve((1 << len(values)) - 1))


def _random_tree(
    values: list[int], width: int, rm: int, rng: random.Random
) -> tuple[int, int]:
    pool, flags = list(values), 0
    while len(pool) > 1:
        a = pool.pop(rng.randrange(len(pool)))
        b = pool.pop(rng.randrange(len(pool)))
        value, new = _exact_add(a, b, width, rm)
        flags |= new
        pool.append(value)
    return pool[0], flags


@pytest.mark.parametrize("sew,dw", [(16, 16), (32, 32), (64, 64), (16, 32), (32, 64)])
def test_sum_operands_have_one_answer(sew: int, dw: int) -> None:
    """Every binary tree over a case's operands gives one value and flag set."""
    rng = random.Random(f"sum operands {sew} {dw}")
    exponent_bits, fraction_bits = rvv_sum_operands.FORMATS[dw]
    canonical = ((1 << (exponent_bits + 1)) - 1) << (fraction_bits - 1)
    # The flags that each kind of operands must raise with an element active.
    raised = {"sticky": 0x01, "tie": 0x01, "invalid": 0x10, "signaling_nan": 0x10}
    for kind in rvv_sum_operands.KINDS:
        for rm in range(5):
            for count in (0, 1, 2, 3, 5, 6, 17, 64):
                seed, elements = rvv_sum_operands.operands(
                    kind, rng, sew, dw, count, rm
                )
                assert len(elements) == count
                values, base = _sum_leaves(seed, elements, sew, dw)
                if count <= 6:
                    results = _every_tree(values, dw, rm)
                else:
                    results = {_random_tree(values, dw, rm, rng) for _ in range(12)}
                    for order in (values, values[::-1]):  # and both folds
                        total, flags = order[0], 0
                        for value in order[1:]:
                            total, new = _exact_add(total, value, dw, rm)
                            flags |= new
                        results.add((total, flags))
                what = (kind, rm, count, seed, elements)
                assert len(results) == 1, what
                ((value, flags),) = results
                flags |= base
                if not count:
                    assert (value, flags) == (seed, 0), what
                    continue
                if kind in ("invalid", "quiet_nan", "signaling_nan"):
                    assert value == canonical, what
                if kind == "overflow":
                    negative = bool(seed >> (dw - 1))
                    away = rvv_sum_operands.RDN if negative else rvv_sum_operands.RUP
                    expected = 0x05 if sew == dw or rm == away else 0x01
                    assert flags == expected, what
                else:
                    assert flags == raised.get(kind, 0), what


@pytest.mark.parametrize("sew,dw", [(16, 16), (32, 32), (64, 64), (16, 32), (32, 64)])
def test_sum_sticky_avoids_repeated_rmm_rounding(sew: int, dw: int) -> None:
    """Keep a sticky RMM perturbation from growing at halfway rounds."""
    rng = random.Random(f"sum RMM perturbation {sew} {dw}")
    sign_bit = 1 << (dw - 1)
    for count in (1, 6, 64, 128, 256):
        for _ in range(4):
            seed, elements = rvv_sum_operands.operands(
                "sticky", rng, sew, dw, count, rvv_sum_operands.RMM
            )
            leaves, _ = _sum_leaves(seed, elements, sew, dw)
            tiny, *large = sorted(leaves, key=lambda value: value & (sign_bit - 1))
            assert all((value ^ tiny) & sign_bit for value in large)


@pytest.mark.parametrize("sew,dw", [(16, 32), (32, 64)])
def test_sum_widening_avoids_repeated_nearest_rounding(sew: int, dw: int) -> None:
    """At the end of the wider range, use one perturbation with one set bit."""
    rng = random.Random(f"sum range end {sew} {dw}")
    rmm = rvv_sum_operands.RMM
    fraction_mask = (1 << rvv_sum_operands.FORMATS[sew][1]) - 1
    sign_bit = 1 << (sew - 1)
    for count in (1, 6, 64, 128, 256):
        for rm in (rvv_sum_operands.RNE, rmm):
            seed, elements = rvv_sum_operands.operands(
                "overflow", rng, sew, dw, count, rm
            )
            nonzero = [value for value in elements if value & (sign_bit - 1)]
            assert len(nonzero) == 1
            (tiny,) = nonzero
            magnitude = tiny & (sign_bit - 1)
            assert magnitude < rvv_sum_operands.infinity(0, sew)
            assert not magnitude & fraction_mask
            assert ((seed >> (dw - 1)) != bool(tiny & sign_bit)) == (rm == rmm)


@pytest.mark.parametrize("wide", [False, True])
def test_sum_rewrite_poisons_both_inputs_at_zero_length(
    tmp_path: Path, wide: bool
) -> None:
    """All elements in both source groups are inactive when vl is zero."""
    path = tmp_path / "sum.S"
    op = "vfwredusum.vs" if wide else "vfredusum.vs"
    loads = "".join(
        f"li a5, {16 * register}\n"
        "add a0, a0, a5\n\n"
        f"# Load data into v{register} register group.\n"
        "vsetvli t1, x0, e64,m1,tu,mu\n"
        for register in range(3)
    )
    path.write_text(
        f"csrwi frm, 0\n{loads}"
        "# -------------- TEST BEGIN --------------\n"
        "li t0, 0\nvsetvli t1, t0, e16,m1,tu,mu\n"
        f"{op} v3, v1, v2, v0.t\n.word 0x0\n\n"
        "testdata:\n" + "  .quad 0x0\n" * 6 + "RVTEST_DATA_END\n"
    )
    rvv_sum_operands.rewrite(path, 128, "sum-0")
    source = path.read_text()
    data = b"".join(
        int(word, 16).to_bytes(8, "little")
        for word in re.findall(r"^\s*\.quad 0x([0-9a-f]+)$", source, re.M)
    )
    assert len(data) == 48
    assert data[:16] == bytes(16)
    for block, width in [(1, 16), (2, 32 if wide else 16)]:
        exponent_bits, fraction_bits = rvv_sum_operands.FORMATS[width]
        exponent_mask = (1 << exponent_bits) - 1
        fraction_mask = (1 << fraction_bits) - 1
        for offset in range(16 * block, 16 * (block + 1), width // 8):
            value = int.from_bytes(data[offset : offset + width // 8], "little")
            assert (value >> fraction_bits) & exponent_mask == exponent_mask
            assert 0 < value & fraction_mask < 1 << (fraction_bits - 1)


@needs_suite
def test_sum_tests_check_fflags(tmp_path: Path) -> None:
    """The rewritten sum tests pass on Spike, and their flag checks are live."""
    names, failures = prepare(
        tmp_path, 128, r"^vfw?redusum\.vs$", None, 2, one=True, rtl=True
    )
    assert not failures and len(names) == 2
    for name in names:
        result = run_on_spike(tmp_path, name, 128)
        assert result.passed, result.message
        source_path = tmp_path / "stage2" / f"{name}.S"
        source = source_path.read_text()
        assert "csrwi fflags, 0\n" in source
        # Raise DZ, which no sum raises, before the sums of the merged test.
        source_path.write_text(source.replace("csrwi fflags, 0\n", "csrwi fflags, 8\n"))
        broken = run_on_spike(tmp_path, name, 128)
        assert not broken.passed and broken.message.startswith("spike exit"), broken


@needs_suite
def test_frost_image_equivalence_and_bounds(tmp_path: Path) -> None:
    """Match the default app images and reject an allocation beyond modeled DDR."""
    if not (RISCV_TESTS_APP_DIR / "riscv-tests/env/encoding.h").is_file():
        pytest.skip("the FROST image build needs the riscv-tests environment submodule")
    names, failures = prepare(tmp_path, 128, r"^vadd\.vv$", None, 1, one=True, rtl=True)
    assert len(names) == 1 and not failures
    source = tmp_path / "stage2" / f"{names[0]}.S"
    reference = tmp_path / "reference"
    reference.mkdir()
    # Run the ordinary all target in a private copy of the app's build layout.
    app = reference / "sw/apps/riscv_tests"
    app.mkdir(parents=True)
    for item in RISCV_TESTS_APP_DIR.iterdir():
        if item.name in {
            "Makefile",
            "riscv-tests",
            "riscv_test.h",
            "crt0_riscv_tests_ddr.S",
            "link_riscv_tests_ddr.ld",
        }:
            (app / item.name).symlink_to(item)
    (reference / "sw/common").symlink_to(REPO_ROOT / "sw/common")
    build = run_tool(
        [
            "make",
            "all",
            "MEM_CONFIG=ddr",
            "ENV=p",
            f"TEST_SRC={source}",
            f"ARCH={RTL_MARCH}",
            f"EXTRA_INCLUDES=-I{SUITE_DIR / 'macros/general'}",
            f"TEST_CFLAGS={' '.join(GCC_TEST_OPTIONS)}",
        ],
        cwd=app,
    )
    assert build.returncode == 0, build.stderr
    image = tmp_path / "image"
    assert not compile_for_frost(source, 128, image, DEFAULT_DDR_BYTES)
    for filename in IMAGE_FILES:
        assert (image / filename).read_bytes() == (app / filename).read_bytes()
    assert not (image / "sw.S").exists()
    symbols = run_tool([f"{RISCV_PREFIX}nm", "--defined-only", str(image / "sw.elf")])
    end = re.search(r"^([0-9a-fA-F]+) \w _heap_end$", symbols.stdout, re.M)
    assert end, symbols.stderr
    footprint = int(end[1], 16) - 0x80000000
    assert not compile_for_frost(source, 128, image, footprint)
    error = compile_for_frost(source, 128, image, footprint - 1)
    assert ".heap" in error and "overflowed by 1 byte" in error


def test_shard_weights_use_cycles(tmp_path: Path) -> None:
    """A measured split and an estimated split use the same cost units."""
    names = ["a-0", "b-0", "c-0", "d-0"]
    for n in names:
        (tmp_path / f"{n}.S").write_text(".word 0x20000b\n" * (8 if n == "a-0" else 1))
    profile = tmp_path / "history.jsonl"
    profile.write_text(
        json.dumps({"name": "b-0", "vlen": 128, "verdict": "PASS", "cycles": 100})
        + "\n"
    )
    weights = shard_weights(tmp_path, names, 128, profile.read_bytes())
    assert weights == {"a-0": 800, "b-0": 100, "c-0": 100, "d-0": 100}
    assert select_shard(weights, 1, 2) == ["a-0"]
    assert select_shard(weights, 2, 2) == ["b-0", "c-0", "d-0"]


def test_shard_weights_use_wall_time(tmp_path: Path) -> None:
    """Use the larger observation and reject invalid or duplicate timings."""
    header = b"vlen,name,main_ms,complete_ms\n"
    profile = header + b"128,a,10,20\n128,b,30,22\n128,c,,40\n128,d,15,\n256,a,90,105\n"
    assert shard_weights(tmp_path, ["a", "b", "c", "d"], 128, profile) == {
        "a": 20,
        "b": 30,
        "c": 40,
        "d": 15,
    }
    for invalid in (b"128,a,1,2\n", b"128,e,,\n", b"128,e,0,10\n"):
        with pytest.raises(ValueError, match="invalid or duplicate"):
            shard_weights(tmp_path, ["a", "e"], 128, profile + invalid)
    with pytest.raises(ValueError, match="no measurements for VLEN 512"):
        shard_weights(tmp_path, ["a"], 512, profile)


def test_shard_schedules_programs_missing_wall_time(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unmeasured program gets the longest time recorded at its width."""
    profile = (
        b"vlen,name,main_ms,complete_ms\n"
        b"128,vadd_vv-0,20,10\n"
        b"128,vmul_vv-0,,150\n"
        b"256,vsub_vv-0,900,1000\n"
    )
    names = ["vsub_vv-0", "vadd_vv-0", "vand_vv-0"]
    weights = shard_weights(tmp_path, names, 128, profile)
    assert weights == {"vadd_vv-0": 20, "vand_vv-0": 150, "vsub_vv-0": 150}
    assert select_shard(weights, 1, 2) == ["vadd_vv-0", "vand_vv-0"]
    assert select_shard(weights, 2, 2) == ["vsub_vv-0"]
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.splitlines() == [
        "warning: no wall time for vand_vv-0 at VLEN 128, using 150 ms",
        "warning: no wall time for vsub_vv-0 at VLEN 128, using 150 ms",
    ]


def test_calibrated_shard_weights() -> None:
    """Check measured and estimated splits even when the reference is filtered out."""
    profile = (
        b"vlen,name,cycles,shard_weight,form_weight,source_weight\n"
        b"128,vadd_vv-1,100,11500,15000,12\n"
        b"128,vadd_vv-2,260,34500,,\n"
        b"256,vadd_vv-1,200,23000,30000,20\n"
    )
    source = {"vadd_vv-0": 6, "vadd_vv-1": 12, "vadd_vv-2": 24}
    assert calibrated_shard_weights(source, 128, profile, True) == {
        "vadd_vv-0": 50,
        "vadd_vv-1": 100,
        "vadd_vv-2": 260,
    }
    assert calibrated_shard_weights(source, 128, profile, False) == {
        "vadd_vv-0": 7500,
        "vadd_vv-1": 11500,
        "vadd_vv-2": 34500,
    }
    assert calibrated_shard_weights({"vadd_vv-0": 6}, 256, profile, False) == {
        "vadd_vv-0": 9000
    }
    with pytest.raises(ValueError, match="duplicate"):
        calibrated_shard_weights(
            source, 128, profile + b"128,vadd_vv-2,10,20,,\n", False
        )
    with pytest.raises(ValueError, match="missing VLEN 128 scale for vsub_vv"):
        calibrated_shard_weights({"vsub_vv-0": 1}, 128, profile, False)


@needs_suite
def test_exact_generated_split(tmp_path: Path) -> None:
    """A failure command selects the named split and drops its siblings."""
    name = "vadd_vv-2"
    selected = generate_tests(tmp_path, 128, ".*", rtl=True, test_name=name)
    assert selected == [name]
    assert parse_makefrag((tmp_path / "Makefrag").read_text()) == [name]
    assert [f.stem for f in (tmp_path / "stage1").glob("*.S")] == [name]
    assert generate_tests(tmp_path, 128, ".*", rtl=True, test_name="vadd_vv-999") == []


def test_one_per_form_rotation() -> None:
    """Selection is independent of enumeration order and covers early and late splits."""
    names = [f"{form}-{i}" for form in ("vadd_vv", "vfadd_vf") for i in range(12)]
    by_vlen = [one_per_form(names, v) for v in SUPPORTED_VLENS]
    assert by_vlen == [one_per_form(names[::-1], v) for v in SUPPORTED_VLENS]
    for chosen in zip(*by_vlen, strict=True):
        assert len({name.rsplit("-", 1)[0] for name in chosen}) == 1
        assert {int(name.rsplit("-", 1)[1]) // 4 for name in chosen} == {0, 1, 2}


def test_native_vector_verdict_needs_fresh_guest_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A zero exit and a PASS in the process log cannot certify a vector image."""
    from test_run_cocotb import ddr_model_timing

    monkeypatch.setenv("FROST_DDR_MODEL_SEED", "rvv-2")
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", "-GDDR_MODEL_LATENCY=160")
    for name in IMAGE_FILES:
        (tmp_path / name).write_text("00000000\n")
    model = VectorSimulator("native", 128, DEFAULT_DDR_BYTES, 200)
    model.binary = tmp_path / "runner"
    model.binary.write_text(
        """#!/bin/bash
set -eu
echo 'diagnostic <<PASS>>'
while [ "$#" -gt 0 ]; do
    case "$1" in
        --uart-out) if [ -f "$2.input" ]; then cp "$2.input" "$2"; fi ;;
        --summary-json) cp "$2.input" "$2" ;;
        +*) echo "$1"; shift; continue ;;
    esac
    shift 2
done
exit "$SIM_STATUS"
"""
    )
    model.binary.chmod(0o755)
    model.env["SIM_STATUS"] = "0"
    uart = tmp_path / "native.uart.input"
    summary = tmp_path / "native-summary.json.input"
    valid = {
        "cycles": 100,
        "advanced_cycles": 100,
        "marker_cycle": 100,
        "reset_cycles": 20,
        "drain_cycles": 0,
        "verdict_check_cycles": 32,
        "assertions_compiled": True,
        "assertions_armed": True,
        "passed": True,
        "failed": False,
        "stop_reason": "marker",
        "uart_bytes": 9,
        "coremark_ticks": None,
    }
    summary.write_text(json.dumps(valid))
    uart.write_bytes(b"<<PASS>>\n")
    positive = model.run(tmp_path)
    assert positive.passed and positive.cycles == 81
    # Pass only the three resolved timing values, keeping explicit pins.
    timing = {**ddr_model_timing("rvv-2"), "DDR_MODEL_LATENCY": 160}
    assert (tmp_path / "native.log").read_text().splitlines()[1:] == [
        f"+{name}={value}" for name, value in timing.items()
    ]
    model.max_cycles = 81  # No room left for the trailing failure check.
    assert not model.run(tmp_path).passed
    model.max_cycles = 200
    uart.unlink()
    assert not model.run(tmp_path).passed  # The previous capture must be removed.
    for data in (
        b"",
        b"<<PASS>>",
        b"x<<PASS>>",
        b"<<PASS>>\n<<FAIL>>",
        b"<<PASS>>\nextra",
    ):
        uart.write_bytes(data)
        summary.write_text(json.dumps({**valid, "uart_bytes": len(data)}))
        assert not model.run(tmp_path).passed
    uart.write_bytes(b"<<PASS>>\n")
    for key, value in (
        ("advanced_cycles", 0),
        ("stop_reason", "checkpoint"),
        ("failed", True),
        ("assertions_armed", False),
        ("assertions_compiled", False),
        ("marker_cycle", 99),
        ("reset_cycles", 0),
        ("cycles", True),
        ("verdict_check_cycles", 0),
        ("coremark_ticks", 1),
    ):
        summary.write_text(json.dumps({**valid, key: value}))
        assert not model.run(tmp_path).passed
    summary.write_text(json.dumps(valid) * 2)
    assert not model.run(tmp_path).passed
    summary.write_text(json.dumps(valid))
    model.env["SIM_STATUS"] = "1"
    assert not model.run(tmp_path).passed


def test_prebuilt_simulator_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bind the artifact to the build inputs, tool, bytes and model geometry."""
    monkeypatch.delenv("DDR_MODEL_LATENCY", raising=False)
    monkeypatch.delenv("FROST_DDR_MODEL_SEED", raising=False)
    monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)

    def version(command: list[str], **kwargs: object) -> str:
        assert command == ["verilator", "--version"]
        assert kwargs["text"] is True
        return "Verilator test fixture\n"

    monkeypatch.setattr(subprocess, "check_output", version)
    model = VectorSimulator("native", 128, DEFAULT_DDR_BYTES, 100)
    build_args = model.model_settings["FROST_VERILATOR_EXTRA_ARGS"].split()
    assert "+define+FROST_RUNTIME_DDR" in build_args
    stage = tmp_path / "checkout"
    hw = stage / "hw"
    rtl = hw / "rtl/example.sv"
    for name in (*rvv_simulator.NATIVE_INPUTS, "rtl/example.sv"):
        path = hw / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
    monkeypatch.setattr(rvv_simulator, "ROOT", stage)

    def make_model(command: list[str], log: Path) -> None:
        model.binary.parent.mkdir(parents=True, exist_ok=True)
        model.binary.write_bytes(rtl.read_bytes())
        model.binary.chmod(0o755)

    monkeypatch.setattr(model, "_make", make_model)
    model.build(tmp_path / "build")
    artifact = tmp_path / "artifact"
    model.export_native(artifact)
    model.use_native(artifact)
    with monkeypatch.context() as patch:
        patch.setenv("FROST_DDR_MODEL_SEED", "rvv-2")
        VectorSimulator("native", 128, DEFAULT_DDR_BYTES, 100).use_native(artifact)
        patch.setenv("DDR_MODEL_LATENCY", "40")
        with pytest.raises(ValueError, match="model settings"):
            VectorSimulator("native", 128, DEFAULT_DDR_BYTES, 100).use_native(artifact)
    for width, capacity in ((256, DEFAULT_DDR_BYTES), (128, 4096)):
        with pytest.raises(ValueError, match="model settings"):
            VectorSimulator("native", width, capacity, 100).use_native(artifact)
    for path in (rtl, *(hw / name for name in rvv_simulator.NATIVE_INPUTS)):
        original = path.read_bytes()
        path.write_bytes(original + b"changed")
        with pytest.raises(ValueError, match="sources"):
            model.use_native(artifact)
        path.write_bytes(original)
    (hw / "rtl/README.md").write_text("Documentation is not a source")
    model.use_native(artifact)
    clean_binary = model.binary
    original = rtl.read_bytes()
    rtl.write_bytes(original + b"changed")
    model.build(tmp_path / "build")
    assert model.binary != clean_binary
    rtl.write_bytes(original)
    restored = tmp_path / "export-after-restore"
    model.export_native(restored)
    with pytest.raises(ValueError, match="sources"):
        model.use_native(restored)
    with monkeypatch.context() as patch:
        patch.setattr(
            subprocess, "check_output", lambda *a, **kw: "different Verilator"
        )
        with pytest.raises(ValueError, match="Verilator version"):
            model.use_native(artifact)
    artifact.write_bytes(b"other executable")
    with pytest.raises(ValueError, match="checksum"):
        model.use_native(artifact)
    monkeypatch.setenv("ENABLE_CACHED_TIER", "0")
    monkeypatch.delenv("MISALIGNED_HW", raising=False)
    uncached = VectorSimulator("native", 128, DEFAULT_DDR_BYTES, 100)
    assert uncached.model_settings["MISALIGNED_HW"] == "0"


def test_native_simulator_compiler_resolution_and_manifest_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """rvv_simulator resolves the default compiler like hw/sim/native/Makefile."""
    with_clang = tmp_path / "with_clang"
    with_clang.mkdir()
    clang_bin = with_clang / "clang++"
    clang_bin.write_text("#!/bin/sh\nexit 0\n")
    clang_bin.chmod(0o755)
    without_clang = tmp_path / "without_clang"
    without_clang.mkdir()

    assert rvv_simulator.native_compiler({"PATH": str(with_clang)}) == "clang++"
    assert (
        rvv_simulator.native_compiler({"PATH": str(with_clang), "FROST_NATIVE_CXX": ""})
        == "clang++"
    )
    assert rvv_simulator.native_compiler({"PATH": str(without_clang)}) == "g++"
    assert (
        rvv_simulator.native_compiler(
            {"PATH": str(with_clang), "FROST_NATIVE_CXX": " g++ "}
        )
        == "g++"
    )
    assert (
        rvv_simulator.native_compiler({"PATH": str(with_clang), "CXX": "g++"}) == "g++"
    )
    assert (
        rvv_simulator.native_compiler(
            {"PATH": str(with_clang), "FROST_NATIVE_CXX": "g++", "CXX": "clang++"}
        )
        == "g++"
    )
    assert (
        rvv_simulator.native_compiler(
            {"PATH": str(with_clang), "FROST_NATIVE_CXX": "clang++", "CXX": "g++"}
        )
        == "clang++"
    )
    for bad in ("clang++ -O2", "bin/clang++", "'g++'", "g++;id"):
        with pytest.raises(ValueError, match="one compiler executable"):
            rvv_simulator.native_compiler({"FROST_NATIVE_CXX": bad})

    monkeypatch.delenv("DDR_MODEL_LATENCY", raising=False)
    monkeypatch.delenv("FROST_DDR_MODEL_SEED", raising=False)
    monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
    monkeypatch.delenv("FROST_NATIVE_CXX", raising=False)
    monkeypatch.delenv("CXX", raising=False)
    monkeypatch.setenv("PATH", f"{with_clang}{os.pathsep}{os.environ['PATH']}")

    stage = tmp_path / "checkout"
    hw = stage / "hw"
    for name in (*rvv_simulator.NATIVE_INPUTS, "rtl/example.sv"):
        path = hw / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
    monkeypatch.setattr(rvv_simulator, "ROOT", stage)
    monkeypatch.setattr(
        subprocess, "check_output", lambda *a, **kw: "Verilator 5.054\n"
    )

    seen_commands: list[list[str]] = []
    model = VectorSimulator("native", 128, DEFAULT_DDR_BYTES, 100)
    assert model.model_settings["FROST_NATIVE_CXX"] == "clang++"

    def fake_make(command: list[str], log: Path) -> None:
        seen_commands.append(list(command))
        model.binary.parent.mkdir(parents=True, exist_ok=True)
        model.binary.write_bytes(b"binary")
        model.binary.chmod(0o755)

    monkeypatch.setattr(model, "_make", fake_make)
    model.build(tmp_path / "build")
    assert "FROST_NATIVE_CXX=clang++" in seen_commands[-1]
    artifact = tmp_path / "artifact"
    model.export_native(artifact)

    # Explicit clang++ matches the unset default.
    with monkeypatch.context() as patch:
        patch.setenv("FROST_NATIVE_CXX", " clang++ ")
        VectorSimulator("native", 128, DEFAULT_DDR_BYTES, 100).use_native(artifact)

    # Rolling back via FROST_NATIVE_CXX=g++ or CXX=g++ rejects the clang++ artifact.
    for var in ("FROST_NATIVE_CXX", "CXX"):
        with monkeypatch.context() as patch:
            patch.setenv(var, "g++")
            with pytest.raises(ValueError, match="model settings"):
                VectorSimulator("native", 128, DEFAULT_DDR_BYTES, 100).use_native(
                    artifact
                )


def test_merge_shard_results(tmp_path: Path) -> None:
    """Disjoint shards must identify one profile and cover one complete selection."""
    names = ["vadd_vv-0", "vsub_vv-0"]
    identity = {
        "selection_sha256": selection_sha256(names, 128),
        "profile_sha256": hashlib.sha256(b"profile A").hexdigest(),
    }
    rows = [
        result_record(VectorTestResult(n, True), "native", 128, identity) for n in names
    ]
    parts = [tmp_path / n for n in names]
    output = tmp_path / "complete.jsonl"
    for path, row in zip(parts, rows, strict=True):
        path.write_text(json.dumps(row) + "\n")
    assert merge_results(parts[::-1], output) == 0
    complete = output.read_bytes()
    assert [json.loads(line) for line in complete.splitlines()] == rows
    with pytest.raises(ValueError, match="complete selection"):
        merge_results(parts[:1], output)
    with pytest.raises(ValueError, match="duplicate test"):
        merge_results([parts[0], parts[0]], output)
    for key in identity:
        other = {**rows[1], key: hashlib.sha256(b"other").hexdigest()}
        parts[1].write_text(json.dumps(other) + "\n")
        with pytest.raises(ValueError, match="differs"):
            merge_results(parts, output)
    assert output.read_bytes() == complete
    parts[1].write_text(json.dumps({**rows[1], "verdict": "FAIL"}) + "\n")
    assert merge_results(parts, output) == 1
    assert json.loads(output.read_text().splitlines()[1])["verdict"] == "FAIL"


@needs_suite
@pytest.mark.parametrize("vlen", [128, 256])
def test_spike_sample(vlen: int, tmp_path: Path) -> None:
    """A sample of generated tests passes on Spike at VLEN 128 and 256."""
    results = run_spike_tests(tmp_path, vlen, SAMPLE_PATTERN, shard=(1, 4), jobs=4)
    assert results, "the generator produced no tests"
    failed = [f"{r.name}: {r.message}" for r in results if not r.passed]
    assert not failed, "\n".join(failed)


@needs_suite
def test_reused_work_directory_and_relative_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative work directory works, and a rerun there starts clean."""
    monkeypatch.chdir(tmp_path)
    first = run_spike_tests(Path("work"), 128, r"^vadd\.vv$", jobs=2)
    assert first and all(r.passed for r in first)
    second = run_spike_tests(Path("work"), 128, r"^vsub\.vv$", jobs=2)
    assert second and all(r.passed for r in second)
    assert not any(r.name.startswith("vadd_vv") for r in second)


def test_instruction_classes() -> None:
    """Examples from each class land in it."""
    examples = {
        "vle8_v-0": "load-store",
        "vlseg2e8ff_v-1": "load-store",
        "vsse32_v-0": "load-store",
        "vaesdf_vv-0": "crypto",
        "vsha2ms_vv-2": "crypto",
        "vclmul_vx-0": "bitmanip",
        "vcpop_v-0": "bitmanip",
        "vcpop_m-0": "mask-permute-reduce",
        "vfirst_m-0": "mask-permute-reduce",
        "vmsbf_m-0": "mask-permute-reduce",
        "vmsof_m-1": "mask-permute-reduce",
        "vredsum_vs-0": "mask-permute-reduce",
        "vslidedown_vx-0": "mask-permute-reduce",
        "vfadd_vv-0": "float",
        "vmfeq_vv-0": "float",
        "vadd_vv-0": "integer",
        "vsll_vi-0": "integer",
        "vsext_vf2-0": "integer",
    }
    for name, kind in examples.items():
        assert instruction_class(name) == kind, name
    assert set(examples.values()) == set(INSTRUCTION_CLASSES)


@needs_suite
def test_class_selection(tmp_path: Path) -> None:
    """--class keeps only that class, and only its sources remain."""
    names = generate_tests(
        tmp_path, 128, r"^(vadd\.vv|vle[[:digit:]]\.v|vfadd\.vv)$", None, "load-store"
    )
    assert names and all(n.startswith("vle8_v") for n in names)
    assert sorted(p.stem for p in (tmp_path / "stage1").glob("*.S")) == names


@needs_suite
def test_sample_shard_changes_selection(tmp_path: Path) -> None:
    """Adjacent shards identify the same complete selection and exact profile bytes."""
    profile = tmp_path / "history.jsonl"
    profile.write_bytes(
        b'{"name":"vadd_vv-0","vlen":128,"verdict":"PASS","cycles":100}\n'
    )
    first = generate_tests(
        tmp_path / "a", 128, SAMPLE_PATTERN, (1, 2), cycle_profile=profile
    )
    second = generate_tests(
        tmp_path / "b", 128, SAMPLE_PATTERN, (2, 2), cycle_profile=profile
    )
    assert first and second and not set(first) & set(second)
    expected = {
        "selection_count": len(first) + len(second),
        "selection_sha256": selection_sha256(first + second, 128),
        "profile_sha256": hashlib.sha256(profile.read_bytes()).hexdigest(),
    }
    for part in ("a", "b"):
        assert json.loads((tmp_path / part / "selection.json").read_text()) == expected


@pytest.mark.cocotb
@pytest.mark.slow
@pytest.mark.skipif(
    os.environ.get("FROST_RVV_TESTS_RTL") != "1",
    reason="set FROST_RVV_TESTS_RTL=1 to run the vector RTL sample",
)
@needs_suite
def test_rtl_sample(tmp_path: Path) -> None:
    """A sample of generated tests passes on the simulated core."""
    vlen = int(os.environ.get("FROST_RVV_TESTS_VLEN", str(DEFAULT_VLEN)))
    results = run_rtl_tests(tmp_path, vlen, RTL_SAMPLE_PATTERN, shard=(1, 4))
    failed = [f"{r.name}: {r.message}" for r in results if not r.passed]
    assert results and not failed, "\n".join(failed)


@pytest.mark.cocotb
@pytest.mark.slow
@pytest.mark.skipif(
    os.environ.get("FROST_RVV_TESTS_RTL") != "1", reason="set FROST_RVV_TESTS_RTL=1"
)
@needs_suite
def test_native_parity_and_corrupt_check(tmp_path: Path) -> None:
    """Both benches pass the same image and a flipped expected bit fails natively."""
    names, failures = prepare(tmp_path, 128, r"^vle8\.v$", None, 1, rtl=True, one=True)
    assert len(names) == 1 and not failures
    source = tmp_path / "stage2" / f"{names[0]}.S"
    image = tmp_path / "images" / names[0]
    assert not compile_for_frost(source, 128, image)
    native = VectorSimulator("native", 128, DEFAULT_DDR_BYTES, 1_000_000)
    native.build(tmp_path / "native")
    cocotb = VectorSimulator("verilator", 128, DEFAULT_DDR_BYTES, 1_000_000)
    cocotb.build(tmp_path / "verilator")
    (image / "results.xml").write_text("<testsuites/>\n")
    reference, candidate = cocotb.run(image), native.run(image)
    assert reference.passed and candidate.passed, (reference, candidate)
    assert reference.image_sha256 == candidate.image_sha256
    assert reference.cycles == candidate.cycles
    native.max_cycles = 100
    stopped = native.run(image)
    assert not stopped.passed and stopped.cycles == 100
    assert "100-cycle limit" in stopped.message
    native.max_cycles = 1_000_000
    text, changes = re.subn(
        r"(TEST_CASE\(\d+,\s*t0,\s*)(0x[0-9a-fA-F]+)",
        lambda m: m[1] + hex(int(m[2], 16) ^ 1),
        source.read_text(),
        count=1,
    )
    assert changes == 1
    source.write_text(text)
    assert not compile_for_frost(source, 128, image)
    failed = native.run(image)
    assert (
        not failed.passed and failed.assertions_armed and "<<FAIL>>" in failed.message
    )
    assert failed.image_sha256 != candidate.image_sha256


@pytest.mark.cocotb
@pytest.mark.slow
@pytest.mark.skipif(
    os.environ.get("FROST_RVV_TESTS_RTL") != "1", reason="set FROST_RVV_TESTS_RTL=1"
)
@needs_suite
def test_native_rejects_modified_rtl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An executable built with a failing RTL assertion cannot run in a clean tree."""
    names, failures = prepare(tmp_path, 128, r"^vle8\.v$", None, 1, rtl=True, one=True)
    assert len(names) == 1 and not failures
    image = tmp_path / "images" / names[0]
    assert not compile_for_frost(tmp_path / "stage2" / f"{names[0]}.S", 128, image)
    modified = tmp_path / "modified"
    shutil.copytree(
        REPO_ROOT / "hw", modified / "hw", ignore=shutil.ignore_patterns("sim_build")
    )
    # The simulator's Makefile runs this script to choose the RVY options.
    (modified / "tests").mkdir()
    shutil.copy2(REPO_ROOT / "tests/sim_rvy.py", modified / "tests/sim_rvy.py")
    top = modified / "hw/rtl/frost.sv"
    marker = "endmodule : frost"
    original = top.read_text()
    assert original.count(marker) == 1
    top.write_text(
        original.replace(
            marker,
            "always @(posedge i_clk) if (uart_write_enable_from_cpu)\n"
            '  assert (uart_write_data_from_cpu != 8\'h3c) else $error("unexpected UART marker");\n'
            + marker,
        )
    )
    with monkeypatch.context() as patch:
        patch.setattr(rvv_simulator, "ROOT", modified)
        model = VectorSimulator("native", 128, DEFAULT_DDR_BYTES, 1_000_000)
        model.build(tmp_path / "build")
        artifact = modified / "artifact/frost-native"
        model.export_native(artifact)
        model.use_native(artifact)
        result = model.run(image)
        assert not result.passed and result.assertions_armed
        assert "unexpected UART marker" in result.message
    copied = tmp_path / "download"
    shutil.copytree(artifact.parent, copied)
    consumer = VectorSimulator("native", 128, DEFAULT_DDR_BYTES, 1_000_000)
    with pytest.raises(ValueError, match="prebuilt simulator sources"):
        consumer.use_native(copied / "frost-native")


def positive_int(value: str) -> int:
    """Parse a strictly positive job count, budget or memory size."""
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def main() -> int:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--vlen", type=int, choices=SUPPORTED_VLENS, default=DEFAULT_VLEN
    )
    parser.add_argument("--pattern", default=".*", help="regex on instruction names")
    parser.add_argument(
        "--test", help="run one exact generated name, including its split"
    )
    parser.add_argument("--class", dest="instruction_kind", choices=INSTRUCTION_CLASSES)
    parser.add_argument(
        "--one-per-form", action="store_true", help="select one split per instruction"
    )
    parser.add_argument(
        "--shard", type=parse_shard, help="weighted shard K/N (1-based)"
    )
    parser.add_argument(
        "--cycle-profile",
        "--shard-profile",
        type=Path,
        help="balance shards using prior JSONL results or a CI cycle or wall-time profile",
    )
    parser.add_argument(
        "--jobs",
        type=positive_int,
        default=4,
        help="parallel generation and image builds",
    )
    parser.add_argument("--rtl", action="store_true", help="run on the simulated core")
    parser.add_argument(
        "--simulator", choices=("verilator", "native"), default="verilator"
    )
    parser.add_argument(
        "--rtl-jobs", type=positive_int, default=1, help="concurrent RTL processes"
    )
    parser.add_argument(
        "--sim-threads",
        type=positive_int,
        default=1,
        help="Verilator threads per native build",
    )
    artifact = parser.add_mutually_exclusive_group()
    artifact.add_argument(
        "--build-sim",
        type=Path,
        help="write the native simulator and its .json settings, then exit",
    )
    artifact.add_argument(
        "--prebuilt-sim", type=Path, help="use a checked --build-sim artifact"
    )
    parser.add_argument(
        "--results-jsonl", type=Path, help="write one RTL result per selected image"
    )
    parser.add_argument(
        "--merge-results",
        type=Path,
        nargs="+",
        metavar="SHARD",
        help="verify and merge a complete set of shard JSONL files",
    )
    parser.add_argument(
        "--max-cycles", type=positive_int, default=DEFAULT_RTL_MAX_CYCLES
    )
    parser.add_argument(
        "--ddr-bytes",
        type=positive_int,
        default=os.environ.get("DDR_MODEL_BYTES", str(DEFAULT_DDR_BYTES)),
    )
    parser.add_argument("--workdir", type=Path, help="keep this invocation's files")
    parser.add_argument(
        "--list", action="store_true", help="print the selected tests and exit"
    )
    args = parser.parse_args()
    if args.merge_results:
        if not args.results_jsonl:
            parser.error("--merge-results requires an output file via --results-jsonl")
        try:
            return merge_results(args.merge_results, args.results_jsonl)
        except (OSError, ValueError) as exc:
            parser.exit(1, f"error: {exc}\n")
    if (args.build_sim or args.prebuilt_sim or args.sim_threads != 1) and not (
        args.rtl and args.simulator == "native"
    ):
        parser.error("native simulator build options require --rtl --simulator native")
    if not args.rtl and (
        args.results_jsonl or args.rtl_jobs != 1 or args.simulator == "native"
    ):
        parser.error("RTL execution options require --rtl")
    if args.cycle_profile and not args.shard:
        parser.error("--shard-profile/--cycle-profile requires --shard")
    if (
        args.results_jsonl
        and args.cycle_profile
        and args.results_jsonl.resolve() == args.cycle_profile.resolve()
    ):
        parser.error(
            "use a separate output file for --results-jsonl and the shard profile"
        )
    if not args.build_sim and not suite_available():
        parser.error(
            f"riscv-vector-tests not found in {SUITE_DIR}; rebuild the image from the repository Dockerfile"
        )
    with (
        tempfile.TemporaryDirectory(prefix="rvv_tests_")
        if args.workdir is None
        else nullcontext(str(args.workdir)) as directory
    ):
        workdir = Path(directory).resolve()
        workdir.mkdir(parents=True, exist_ok=True)
        try:
            if args.build_sim:
                model = VectorSimulator(
                    "native", args.vlen, args.ddr_bytes, args.max_cycles
                )
                model.build(workdir / f"native-v{args.vlen}", args.sim_threads)
                model.export_native(args.build_sim)
                return 0
            if args.list:
                names = generate_tests(
                    workdir,
                    args.vlen,
                    args.pattern,
                    args.shard,
                    args.instruction_kind,
                    rtl=args.rtl,
                    one=args.one_per_form,
                    jobs=args.jobs,
                    cycle_profile=args.cycle_profile,
                    test_name=args.test,
                )
                for name in names:
                    print(name)
                return int(
                    not names and (args.shard is not None or args.test is not None)
                )
            if args.rtl:
                results = run_rtl_tests(
                    workdir,
                    args.vlen,
                    args.pattern,
                    args.shard,
                    str(args.max_cycles),
                    args.jobs,
                    args.instruction_kind,
                    simulator=args.simulator,
                    prebuilt_sim=args.prebuilt_sim,
                    rtl_jobs=args.rtl_jobs,
                    sim_threads=args.sim_threads,
                    ddr_bytes=args.ddr_bytes,
                    one=args.one_per_form,
                    results_jsonl=args.results_jsonl,
                    cycle_profile=args.cycle_profile,
                    test_name=args.test,
                )
            else:
                results = run_spike_tests(
                    workdir,
                    args.vlen,
                    args.pattern,
                    args.shard,
                    args.jobs,
                    args.instruction_kind,
                    one=args.one_per_form,
                    cycle_profile=args.cycle_profile,
                    test_name=args.test,
                )
            return report(results)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1


if __name__ == "__main__":
    sys.exit(main())
