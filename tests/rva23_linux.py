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

"""Build and audit opt-in Linux profile ELFs or verify a matching guest transcript."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import struct
import subprocess
import sys
from itertools import product
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "verif"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cocotb_tests import rva23_u_exec as q0
from cocotb_tests.rva23_common import Image, POISON
from linux import debian_kernel

ROOT: Path = Path(__file__).resolve().parents[1]

SRC = ROOT / "linux/buildroot-external/package/frost-stress/src"
APP = ROOT / "sw/apps/rva23_u_exec"
TARGET = ROOT / "verif/targets/rva23_non_h.json"
COMPILERS = ("gcc", "clang")
MATRIX: tuple[tuple[str, str, str], ...] = tuple(
    product(COMPILERS, ("O2", "O3"), ("static", "pie"))
)
LAUNCHER = "frost_rva23_launch"
FIXTURE = "libstatefixture.so"
MISSING = "negative/missing"
# Everything the two suites build to run on a guest. The exec payloads and the
# state cells share the compiler-cell names. No default Linux image holds any.
GUEST_ARTIFACTS: tuple[str, ...] = (
    LAUNCHER,
    FIXTURE,
    MISSING,
    *("-".join(combo) for combo in MATRIX),
)
LOADERS = {
    "musl": "/lib/ld-musl-riscv64.so.1",
    "glibc": "/lib/ld-linux-riscv64-lp64d.so.1",
}
KEYS = (3, 4, 16, 6, 12, 15, 9, 10, 0x7FFFFFFF)
BITS = {
    2: [56, 57],
    3: [0],
    4: [0],
    5: [1],
    6: [3, 4, 5],
    8: [50],
    9: [51],
    15: [36],
    17: [55],
    18: [60],
    19: [6],
    20: [28],
    21: [16],
    22: [2],
    23: [31],
    24: [17],
    25: [26],
    26: [29],
    27: [35],
    28: [42],
    29: [47],
    30: [44],
    31: [32],
    32: [48],
    33: [49],
}
SECOND = {10: 3, 11: 4, 12: 2, 13: 1, 14: 5}
# The pinned kernel's default policy denies these U-mode operations, so their
# rows end in SIGILL at the denied instruction: direct cycle and instret reads
# (row 8), a direct HPM counter read (row 9) and cbo.inval (row 17, which runs
# cbo.clean and cbo.flush first).
DENIED = (8, 9, 17)


def digest(file: Path) -> str:
    """Hash one artifact independently of the guest."""
    with file.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def architecture(text: str) -> set[str]:
    """Remove version suffixes only. Embedded digits name features and widths."""
    match = re.search(r'Tag_RISCV_arch:\s*"rv64([^"]+)"', text)
    assert match, "missing architecture"
    tokens = {re.sub(r"\d+p\d+$", "", t) for t in match[1].split("_")}
    if "b" in tokens:
        tokens.update(("zba", "zbb", "zbs"))
    if "a" in tokens:
        tokens.update(("zaamo", "zalrsc"))
    if "c" in tokens:
        tokens.update(("zca", "zcd"))
    allowed = set(n.lower() for n in q0.NAMES[1:]) | set("i")
    allowed.update(
        "zba zbb zbs zifencei zmmul zaamo zalrsc zca zcd zve32f zve32x zve64d zve64f zve64x zvkb zvl32b zvl64b zvl128b zvl256b".split()
    )
    assert tokens <= allowed, f"unexpected ISA {tokens - allowed}"
    return tokens


def check_header(text: str, form: str, loader: str) -> None:
    """Keep object ABI, static linking and dynamic loading as independent gates."""
    for pattern in (
        r"Class:\s+ELF64",
        r"Data:.*little endian",
        r"Machine:\s+RISC-V",
        "double-float ABI",
        "Tag_RISCV_stack_align: 16-bytes",
    ):
        assert re.search(pattern, text), f"ABI {pattern}"
    kind = {"static": "EXEC", "pie": "DYN", "object": "REL"}[form]
    assert re.search(rf"Type:\s+{kind}\b", text), f"ELF {kind}"
    if form == "pie":
        assert "INTERP" in text and f"interpreter: {loader}]" in text, "PT_INTERP"
        assert re.search(r"FLAGS_1.*PIE", text) and "(NEEDED)" in text, (
            "dynamic linkage"
        )
    elif form == "static":
        assert "INTERP" not in text and "(NEEDED)" not in text, "static linkage"
    if form != "object":
        assert "TEXTREL" not in text and "R_RISCV_COPY" not in text, "unsafe relocation"


def scan(disassembly: str, scalar: bool = False) -> dict[str, int]:
    """Check numeric GNU disassembly for requirements beyond the profile."""
    counts = {"instructions": 0, "vector": 0}
    sew = None
    for match in re.finditer(
        r"^[ \t]*[0-9a-f]+:\s+([0-9a-f]{4,8})\s+(\S+)(.*)$", disassembly, re.M
    ):
        raw, op, operands = match.groups()
        insn = int(raw, 16)
        opcode = insn & 127
        assert not re.match(
            r"(clmul|f(add|sub|mul|div|sqrt|madd|msub|nmsub|nmadd|min|max|eq|lt|le|class|sgnj\w*)\.h|.*bf16|hfence|h[ls]v)",
            op,
        ), f"forbidden instruction {op}"
        assert insn & 0xFE00707F not in (0x0A001033, 0x0A002033, 0x0A003033), (
            "forbidden instruction Zbc"
        )
        if opcode in (0x43, 0x47, 0x4B, 0x4F, 0x53) and (insn >> 25) & 3 == 2:
            assert opcode == 0x53 and insn >> 27 in (8, 28, 30), (
                "forbidden instruction Zfh"
            )
        if op.startswith("vset"):
            width = re.search(r"\be(8|16|32|64)\b", operands)
            sew = int(width[1]) if width else None
        if sew == 16 and op.startswith("vf"):
            assert op in ("vfwcvt.f.f.v", "vfncvt.f.f.w"), "forbidden instruction Zvfh"
        vector_mem = opcode in (7, 39) and ((insn >> 12) & 7) in (0, 5, 6, 7)
        vector_csr = (
            opcode == 0x73
            and insn >> 20 in (8, 9, 10, 15, 0xC20, 0xC21, 0xC22)
            and bool(insn & 0x7000)
        )
        if op.startswith("v") or opcode == 0x57 or vector_mem or vector_csr:
            assert not scalar, "vector instruction in scalar code"
            counts["vector"] += 1
        counts["instructions"] += 1
    assert counts["instructions"], "missing code"
    return counts


def resolve(root: Path, name: str) -> Path:
    """Resolve interpreter and dependencies inside the chosen sysroot."""
    for directory in (
        "",
        "lib",
        "usr/lib",
        "lib/riscv64-linux-gnu",
        "usr/lib/riscv64-linux-gnu",
    ):
        path = root / directory / name.lstrip("/")
        if path.is_symlink() and path.readlink().is_absolute():
            path = root / path.readlink().as_posix().lstrip("/")
        if path.is_file() and path.resolve().is_relative_to(root):
            return path
    raise ValueError(f"missing library {name}")


def build(
    out: Path, libc: str, prefix: str, sysroot: Path | None, suite: str = "rva23_u_exec"
) -> None:
    """Require both frontends at each optimization and link form, preserving tool logs."""
    out.mkdir(parents=True, exist_ok=True)
    assert not any(out.iterdir()), "output must be empty"
    commands: list[list[str]] = []

    def run(*args: str) -> str:
        commands.append(list(args))
        with (out / "commands.jsonl").open("a") as log:
            print(json.dumps(args), file=log)
        result = subprocess.run(
            args,
            cwd=out,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=45,
        )
        if result.stderr:
            with (out / "diagnostics").open("a") as log:
                print(args, result.stderr, file=log)
        if result.returncode:
            raise RuntimeError(f"{args}: {result.stderr[-3000:]}")
        return result.stdout.strip()

    gcc = prefix + "gcc"
    clang = "/opt/llvm/bin/clang"
    tools = {}
    for name in (
        gcc,
        clang,
        *(prefix + n for n in ("as", "ld", "readelf", "objdump", "nm")),
    ):
        path = shutil.which(name)
        assert path, name
        tools[name] = dict(
            path=path, version=run(name, "--version"), sha256=digest(Path(path))
        )
    triplet = run(gcc, "-dumpmachine")
    assert triplet.startswith("riscv64") and ("musl" in triplet) == (libc == "musl"), (
        triplet
    )
    default = run(gcc, "-print-sysroot")
    assert default and (libc == "musl" or sysroot is not None), (
        "explicit glibc sysroot required"
    )
    root = (sysroot or Path(default)).resolve()
    assert root != Path("/") and (root / "usr/include").is_dir(), "sysroot"
    loader = LOADERS[libc]
    target = "riscv64-unknown-linux-" + ("musl" if libc == "musl" else "gnu")
    sysflag = "--sysroot=" + str(root)
    drivers = {
        "gcc": [gcc, sysflag],
        "clang": [clang, "--no-default-config", "--target=" + target, sysflag],
    }
    base = ["-mabi=lp64d", "-fno-lto", "-I" + str(APP)]
    profile = ["-march=rva23u64", *base]
    scalar = ["-march=rv64gc", *base, "-fno-tree-vectorize", "-fno-builtin"]
    runtime = {
        name: run(gcc, sysflag, "-print-file-name=" + name)
        for name in ("crt1.o", "Scrt1.o", "libgcc.a")
    }
    assert all(Path(p).is_file() for p in runtime.values()), runtime
    inputs = [*sorted(SRC.glob("frost_rva23*")), APP / "ops.inc", TARGET]
    manifest: dict[str, Any] = dict(
        version=1,
        suite="rva23_u_exec",
        libc=libc,
        sysroot=str(root),
        triplet=triplet,
        default_root=default,
        crt=runtime,
        crt_hashes={k: digest(Path(v)) for k, v in runtime.items()},
        non_opcode_properties=[
            "Ziccif",
            "Ziccrse",
            "Ziccamoa",
            "Zicclsm",
            "Za64rs",
            "Zic64b",
            "Zkt",
            "Zvkt",
            "Supm",
        ],
        tools=tools,
        clang_targets=run(clang, "--print-targets"),
        inputs={str(p.relative_to(ROOT)): digest(p) for p in inputs},
        commands=commands,
        objects={},
        artifacts={},
        libraries={loader: digest(resolve(root, loader))},
    )
    state = suite == "rva23_u_state"
    assert state or suite == "rva23_u_exec"
    if state:
        scalar.append("-fno-tree-slp-vectorize")
    for compiler, driver in drivers.items():
        defs = run(*driver, *profile, "-dM", "-E", "-x", "c", "/dev/null")
        assert (
            "#define __riscv_xlen 64" in defs
            and "#define __riscv_v_min_vlen 128" in defs
        ), compiler
        (out / (compiler + ".defines")).write_text(defs + "\n")
        run(*driver, *profile, "-###", "-c", str(SRC / "frost_rva23_payload.c"))
        deps = run(*driver, *profile, "-M", str(SRC / "frost_rva23_payload.c"))
        deps += "\n" + run(*driver, *scalar, "-M", str(SRC / "frost_rva23_probe.c"))
        assert not re.search(r"\s/usr/(local/)?include/", deps), "host headers"
        (out / (compiler + ".deps")).write_text(deps + "\n")

    def inspect(name: str, form: str, kind: str) -> dict[str, Any]:
        path = out / name
        info = run(prefix + "readelf", "-hA", "-lW", "-dW", "-rW", "-sW", name)
        dump = run(prefix + "objdump", "-dr", "-M", "no-aliases,numeric", name)
        (out / (name + ".readelf")).write_text(info + "\n")
        (out / (name + ".dis")).write_text(dump + "\n")
        check_header(info, form, loader)
        tokens = architecture(info)
        counts = scan(dump, kind == "scalar")
        if state and kind == "scalar":
            assert not re.search(
                r"\b(vstart|vcsr|vlenb|vtype|vxrm|vxsat|vl)\b", dump
            ), "early V CSR"
        if state and kind == "state":
            assert "<first_use>:" in dump and "<state_after>:" in dump
            # All extended code must stay within the named assembly leaves.
            inside = False
            for block in re.split(r"(?m)^(?=[0-9a-f]+ <[^>]+>:$)", dump):
                label = re.match(r"[0-9a-f]+ <([^>]+)>:", block)
                if not label:
                    continue
                if label[1] == "first_use":
                    inside = True
                if label[1] == "state_after":
                    inside = False
                if not inside and re.search(
                    r"(?m)^\s*[0-9a-f]+:\s+[0-9a-f]{4,8}\s+\S+", block
                ):
                    scan(block, scalar=True)
        if kind == "profile":
            required = {n.lower() for n in q0.NAMES[1:]} | {
                "i",
                "zvl128b",
                "zba",
                "zbb",
                "zbs",
            }
            assert required <= tokens, f"{name} profile missing {required - tokens}"
            if form != "object":
                assert re.search(r"^\s+TLS\s+0x", info, re.M), f"{name} missing TLS"
        for needed in re.findall(r"Shared library: \[([^]]+)\]", info):
            if state and needed == FIXTURE:
                continue
            manifest["libraries"][needed] = digest(resolve(root, needed))
        return dict(
            sha256=digest(path),
            isa=sorted(tokens),
            relocations=sorted(set(re.findall(r"\bR_RISCV_\w+", info))),
            **counts,
        )

    launcher = LAUNCHER
    run(
        gcc,
        sysflag,
        *scalar,
        "-O2",
        "-static",
        "-no-pie",
        str(SRC / (launcher + ".c")),
        "-o",
        launcher,
    )
    manifest["launcher"] = inspect(launcher, "static", "scalar")
    if state:
        manifest.update(version=2, suite=suite)
        fixture = FIXTURE
        (out / "fixture.c").write_text("int state_ready(void) { return 1; }\n")
        run(
            gcc,
            sysflag,
            *scalar,
            "-shared",
            "-fPIC",
            "-Wl,-soname," + fixture,
            "fixture.c",
            "-o",
            fixture,
        )
        cells = {}
        for compiler, opt, form in MATRIX:
            name = "-".join((compiler, opt, form))
            objects = []
            for suffix, flags, kind in (
                ("c", scalar, "scalar"),
                ("S", profile, "profile"),
            ):
                obj = f"{name}.{suffix}.o"
                source = SRC / ("frost_rva23_state." + suffix)
                run(
                    *drivers[compiler],
                    *flags,
                    "-" + opt,
                    "-fPIE" if form == "pie" else "-fno-pie",
                    "-MD",
                    "-MF",
                    obj + ".d",
                    "-c",
                    str(source),
                    "-o",
                    obj,
                )
                manifest["objects"][obj] = inspect(obj, "object", kind)
                manifest["objects"][obj]["deps"] = digest(out / (obj + ".d"))
                objects.append(obj)
            link = (
                ["-static", "-no-pie"]
                if form == "static"
                else [
                    "-pie",
                    "-L.",
                    "-Wl,--no-as-needed",
                    "-lstatefixture",
                    "-Wl,-rpath,$ORIGIN:/lib",
                ]
            )
            run(gcc, sysflag, *profile, "-Wl,--no-relax", *objects, *link, "-o", name)
            entry = inspect(name, form, "state")
            image = Image(out / name, prefix)
            assert image.instruction("site_first_v") == 0x00807557
            assert image.instruction("site_second_v") == 0xC103F357
            entry.update(
                first=image.pc["site_first_v"],
                second=image.pc["site_second_v"],
                objects=objects,
                segments=image.regions,
                fp_wait=image.pc["state_wait"],
                fp_end=image.pc["state_end"],
                faults=[image.pc["policy_load"], image.pc["policy_store"]],
            )
            manifest["artifacts"][name] = entry
            cells[name] = entry["sha256"]
        for lib in list(manifest["libraries"]):
            library = resolve(root, lib)
            for needed in re.findall(
                r"Shared library: \[([^]]+)\]",
                run(prefix + "readelf", "-dW", str(library)),
            ):
                manifest["libraries"][needed] = digest(resolve(root, needed))
        (out / "audit.json").write_text(json.dumps(manifest, indent=2))
        wire = dict(
            version=2,
            suite=suite,
            libc=libc,
            launcher=digest(out / launcher),
            audit=digest(out / "audit.json"),
            fixture=digest(out / fixture),
            cells=cells,
        )
        (out / "build.json").write_text(json.dumps(wire, separators=(",", ":")))
        return
    for compiler, opt, form in MATRIX:
        name = "-".join((compiler, opt, form))
        objects = []
        for part, suffix in (("payload", "c"), ("ops", "S"), ("probe", "c")):
            obj = f"{name}.{part}.o"
            objects.append(obj)
            source = SRC / f"frost_rva23_{part}.{suffix}"
            flags = scalar if part == "probe" else profile
            run(
                *drivers[compiler],
                *flags,
                "-" + opt,
                "-fPIE" if form == "pie" else "-fno-pie",
                "-c",
                str(source),
                "-o",
                obj,
            )
            manifest["objects"][obj] = inspect(
                obj, "object", "scalar" if part == "probe" else "profile"
            )
            if part == "payload":
                assert "payload_" + compiler in run(prefix + "nm", obj), (
                    "compiler identity"
                )
        link = ["-static", "-no-pie"] if form == "static" else ["-pie"]
        run(gcc, sysflag, *profile, "-Wl,--no-relax", *link, *objects, "-o", name)
        entry = inspect(name, form, "profile")
        image = Image(out / name, prefix)
        q0.audit(image)
        assert "transform" in image.pc and "payload_" + compiler in image.pc, (
            "compiler identity"
        )
        base_va = min(lo for lo, _ in image.regions)
        entry.update(
            objects=objects,
            sites=[image.pc[f"site_{i}"] - base_va for i in range(34)],
            inval=image.pc["site_inval"] - base_va,
        )
        manifest["artifacts"][name] = entry
    # Replace the interpreter only in a disposable copy. Its exec must fail
    # before any instruction in the payload can run.
    bad = out / MISSING
    bad.parent.mkdir()
    data = (out / "gcc-O2-pie").read_bytes()
    assert data.count(loader.encode() + b"\0") == 1
    bad.write_bytes(
        data.replace(
            loader.encode() + b"\0", b"/missing/rva23".ljust(len(loader) + 1, b"\0")
        )
    )
    bad.chmod(0o755)
    manifest["missing"] = digest(bad)
    for lib in manifest["libraries"]:
        resolved = resolve(root, lib)
        (out / (Path(lib).name + ".versions")).write_text(
            run(prefix + "readelf", "-nV", str(resolved)) + "\n"
        )
    (out / "build.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print("Audited", len(manifest["artifacts"]), libc, "payloads and rv64gc launcher")


def isa_tokens(isa: str) -> set[str]:
    """Tokenize single-letter runs and multi-letter names without substring matches."""
    first, *rest = isa.split("_")
    assert first.startswith("rv64") and first[4:].isalpha(), isa
    return set(first[4:]) | set(rest)


def discovery(row: dict[str, Any]) -> dict[str, list[str]]:
    """Check the enabled node, HWCAP and two independent hwprobe views."""
    inv = json.loads(TARGET.read_text())
    assert (
        row["online"] == 1
        and row["hart"] == 0
        and row["status"] in (None, "6f6b617900", "6f6b00")
    ), "enabled hart"

    def strings(key: str) -> list[str]:
        data = bytes.fromhex(row[key])
        assert data.endswith(b"\0"), f"{key} terminator"
        return data[:-1].decode().split("\0")

    assert strings("mmu") == ["riscv,sv39"], "Sv39"
    assert row["blocks"] == ["00000040"] * 3, "BE32 block size"
    assert (
        row["hwcap"] & (mask := sum(1 << (ord(n) - 65) for n in "IMAFDCV")) == mask
    ), "HWCAP"
    (isa,) = strings("isa")
    ext = strings("extensions")
    assert len(ext) == len(set(ext)), "duplicate DT token"
    expected = set(inv["device_tree"]["isa_extensions"])
    assert set(ext) == isa_tokens(isa) == expected, "DT tokens"
    all_cpus, pinned = row["all"], row["pinned"]
    assert all_cpus["bytes"] == 0 and pinned["bytes"] == row["mask_bytes"] > 0, (
        "mask bytes"
    )
    for reply in (all_cpus, pinned):
        assert reply["errno"] != 38, "hwprobe ENOSYS"
        assert reply["rc"] == reply["errno"] == 0, "hwprobe unavailable"
    assert all_cpus["pairs"] == pinned["pairs"], "hart disagreement"
    pairs = pinned["pairs"]
    assert [k for k, _ in pairs] == [*KEYS[:-1], -1] and pairs[-1][1] == 0, (
        "hwprobe keys"
    )
    assert all(0 <= value <= q0.MASK for _, value in pairs), "hwprobe width"
    values = dict(pairs)
    assert values[3] & 1 and [values[k] for k in (6, 12, 15)] == [64] * 3, (
        "hwprobe base or block sizes"
    )
    for bits, index, prefix in (
        ([n for group in BITS.values() for n in group], 4, "b"),
        (list(SECOND.values()), 16, "e"),
    ):
        for bit in sorted(bits, reverse=True):
            assert values[index] & (1 << bit), f"absent {prefix}{bit}"
    tokens = {
        "RV64I": ["i"],
        **{
            e["name"]: e["advertisement"]["isa_tokens"]
            for e in inv["extensions"]
            if e["category"] == "u-mandatory"
        },
    }
    cpuinfo = bytes.fromhex(row["cpuinfo"]).decode()
    filtered = {}
    for key, exposed in re.findall(r"^(isa|hart isa)\s*:\s*(\S+)", cpuinfo, re.M):
        present = isa_tokens(exposed)
        filtered[key] = sorted(expected - present)
    for name in q0.NAMES:
        assert set(tokens[name]) <= set(ext), name
    return filtered


def checksum() -> int:
    """Compute the profile C reduction with explicit uint64 truncations."""
    total = 0
    for i in range(257):
        x = (0xFEDCBA9876543210 * i + 3) & q0.MASK
        total += ((x << 13) | (x >> 51)) ^ (x * 37 + 17)
    return total & q0.MASK


def at_object_offset(maps: str, binary: str, address: int, offset: int) -> bool:
    """Require the address to be the instruction at this offset in the loaded binary.

    The probe reports its saved PC relative to ``__ehdr_start``, which is where the
    mapping of the binary's file offset 0 begins, so the instruction's absolute
    address is that mapping's start plus the offset. It must also lie in an
    executable mapping of the same file.
    """
    mappings = []
    for line in maps.splitlines():
        fields = line.split()
        if len(fields) > 5 and fields[5].endswith("/" + binary):
            low, high = (int(part, 16) for part in fields[0].split("-"))
            mappings.append(
                (low, high, fields[1], int(fields[2], 16), tuple(fields[3:6]))
            )
    heads = [mapping for mapping in mappings if mapping[3] == 0]
    if len(heads) != 1 or address != heads[0][0] + offset:
        return False
    return any(
        low <= address < high and "x" in perms and file == heads[0][4]
        for low, high, perms, _, file in mappings
    )


def validate_child(row: dict[str, Any], entry: dict[str, Any], form: str) -> None:
    """Require an actual child, its object-relative site, untouched bytes and result."""
    i = row["id"]
    if row["status"] or row["bytes"] != 1344 or not row["maps"]:
        raise AssertionError(
            f"{i} child record status={row['status']} bytes={row['bytes']} "
            f"exec_errno={row.get('exec_errno')} PC unavailable"
        )
    maps = bytes.fromhex(row["maps"]).decode()
    assert row["binary"] in maps and "r-x" in maps, "executable map"
    if form == "pie":
        assert "libc" in maps or "ld-musl" in maps, "loader maps"
    if row["error"]:
        assert (
            row["results"] == "a5" * (129 * 8) and row["blocks"] == q0.INITIAL.hex()
        ), "denial canaries"
        kind = "unavailable syscall" if row["error"] == 38 else "policy denied"
        raise AssertionError(f"{i} {kind} errno={row['error']}")
    if i in DENIED:
        where = entry["inval"] if i == 17 else entry["sites"][i]
        assert (row["signal"], row["code"], row["fault_pc"]) == (4, 1, where), (
            f"{i} expected policy denial at pc={where}, got signal {row['signal']} "
            f"code={row['code']} pc={row['fault_pc']}"
        )
        assert at_object_offset(maps, row["binary"], row["address"], where), (
            f"{i} denial address {row['address']:#x} is not offset {where:#x} "
            "of the loaded binary"
        )
    else:
        assert row["signal"] == 0, (
            f"{i} unexpected signal {row['signal']} pc={row['fault_pc']} "
            f"code={row['code']} addr={row['address']}"
        )
        assert row["code"] == row["address"] == row["fault_pc"] == 0, (
            "unreported signal"
        )
    if i == 34:
        assert row["checksum"] == checksum(), "C checksum"
        return
    assert row["site"] == entry["sites"][i] and row["raw"] == q0.SITES[i], f"{i} site"
    trial = q0.Trial(i)
    if i in (10, 18):
        assert row["arg"] and row["arg"] % 4096 == 0, "mapping"
    else:
        assert row["arg"] == trial.operand, f"{i} operand"
    if i == 33:
        assert row["other"] == 1 << 62 and (row["policy"] >> 24) & 127 == 16, "PMLEN"
    got = struct.unpack("<129Q", bytes.fromhex(row["results"]))
    # Rows 8 and 9 trap before their first store; row 17 stores before cbo.inval.
    want = () if i in (8, 9) else q0.results(trial)
    assert got[: len(want)] == want, f"{i} result"
    assert set(got[len(want) :]) == {POISON}, f"{i} canary"
    assert row["blocks"] == q0.memory(trial).hex(), f"{i} memory"


def verify(manifest: Path, records: Path) -> dict[str, Any]:
    """Require all eight compiler cells and all 272 rows in one observation."""
    doc = json.loads(manifest.read_text())
    assert doc["version"] == 1 and doc["suite"] == "rva23_u_exec"
    root = manifest.parent
    lines = [json.loads(line) for line in records.read_text().splitlines()]
    assert all(r["version"] == 1 for r in lines), "record version"
    info, negative, *rows = lines
    assert info["kind"] == "discovery" and info["manifest"] == digest(manifest), (
        "manifest hash"
    )
    assert all(info[k] for k in ("kernel", "root", "firmware")), "guest provenance"
    assert bytes.fromhex(info["kernel"]).decode() == debian_kernel.KERNEL_RELEASE, (
        "kernel release"
    )
    assert (
        info["launcher"]
        == doc["launcher"]["sha256"]
        == digest(root / "frost_rva23_launch")
    ), "launcher identity"
    assert info["vector_control"] >= 0 and info["vector_policy"], "vector policy"
    assert LOADERS[doc["libc"]] in doc["libraries"], "missing loader"
    assert set(info["config"]) == {"CONFIG_RISCV_ISA_V=y", "CONFIG_RISCV_ISA_SUPM=y"}, (
        "guest config"
    )
    filtered = discovery(info)
    assert (
        negative["kind"] == "child"
        and negative["id"] == 0
        and negative["binary"] == "negative/missing"
        and negative["exec_errno"] == 2
        and negative["bytes"] == 4
        and negative["maps"] is None
        and negative["status"] == 127 << 8
    ), "missing interpreter control"
    assert digest(root / "negative/missing") == doc["missing"], "control digest"
    expected = {"-".join(combo) for combo in MATRIX}
    assert set(doc["artifacts"]) == expected, "compiler matrix"
    seen: set[tuple[str, int]] = set()
    binaries = set()
    mapped: dict[str, set[str]] = {}
    for row in rows:
        name = row["binary"]
        entry = doc["artifacts"][name]
        if row["kind"] == "artifact":
            assert name not in binaries and row["digest"] == entry["sha256"] == digest(
                root / name
            ), "binary identity"
            assert entry["objects"] == [
                f"{name}.{part}.o" for part in ("payload", "ops", "probe")
            ], "object list"
            for obj in entry["objects"]:
                assert (
                    obj.startswith(name + ".")
                    and digest(root / obj) == doc["objects"][obj]["sha256"]
                ), "compiler object"
            binaries.add(name)
            continue
        assert row["kind"] == "child" and name in binaries, "child provenance"
        key = name, row["id"]
        assert key not in seen and 0 <= row["id"] <= 34, "duplicate or unknown row"
        seen.add(key)
        validate_child(row, entry, name.split("-")[-1])
        if row["id"] == 0:
            libraries = row["libraries"]
            expected_hashes = (
                set(doc["libraries"].values()) if name.endswith("-pie") else set()
            )
            assert {sha for _, sha in libraries} == expected_hashes, "library identity"
            mapped[name] = {bytes.fromhex(path).decode() for path, _ in libraries}
        maps = bytes.fromhex(row["maps"]).decode()
        assert name in mapped and all(path in maps for path in mapped[name]), (
            "library maps"
        )
    assert seen == set(product(expected, range(35))), "missing results"
    return dict(
        filtered=filtered,
        checksums=8,
        rows=272,
        by_requirement={
            name: dict(
                emitted=8,
                advertised=True,
                policy="cbo.inval denied"
                if i == 17
                else "denied"
                if i in DENIED
                else "allowed",
                executed=0 if i in (8, 9) else 8,
                semantic_companion="separate"
                if i in (8, 9, 10, 11, 12, 14, 16, 17, 19, 21, 25, 32, 33)
                else "checked",
            )
            for i, name in enumerate(q0.NAMES)
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    builder = actions.add_parser("build")
    builder.add_argument(
        "--suite", choices=["rva23_u_exec", "rva23_u_state"], default="rva23_u_exec"
    )
    builder.add_argument("--libc", choices=list(LOADERS), required=True)
    builder.add_argument("--prefix", default="riscv64-linux-")
    builder.add_argument("--sysroot", type=Path)
    builder.add_argument("--out", type=Path, required=True)
    checker = actions.add_parser("verify")
    checker.add_argument(
        "--suite", choices=["rva23_u_exec", "rva23_u_state"], required=True
    )
    checker.add_argument("--manifest", type=Path, required=True)
    checker.add_argument("--records", type=Path, required=True)
    checker.add_argument(
        "--single-boot",
        action="store_true",
        help="check one rva23_u_state hardware boot instead of an emulator pair",
    )
    checker.add_argument("--nonce", help="contents of the bundle's pair file")
    args = parser.parse_args()
    if args.action == "verify":
        if args.single_boot and args.suite != "rva23_u_state":
            parser.error("--single-boot applies to --suite rva23_u_state")
        if args.nonce and not args.single_boot:
            parser.error("--nonce needs --single-boot")
    if args.action == "build":
        build(args.out.resolve(), args.libc, args.prefix, args.sysroot, args.suite)
    elif args.suite == "rva23_u_exec":
        print(json.dumps(verify(args.manifest, args.records), indent=2))
    elif args.single_boot:
        from rva23_qemu import verify_single_boot

        report = verify_single_boot(
            args.manifest.resolve(), args.records.resolve(), args.nonce
        )
        print(json.dumps(report, indent=2))
    else:
        from rva23_qemu import verify_pair

        verify_pair(args.manifest.resolve(), args.records.resolve())
