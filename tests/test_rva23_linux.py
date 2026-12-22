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

"""Fail closed on missing Linux discovery data, ELF substitutions and child faults."""

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

import rva23_linux as linux


def discovery() -> dict[str, Any]:
    """Return a complete single-hart observation with high bits set."""
    dt = json.loads(linux.TARGET.read_text())["device_tree"]
    bits = sum(1 << b for b in {bit for group in linux.BITS.values() for bit in group})
    pairs = [
        [3, 1],
        [4, bits],
        [16, 0x3E],
        [6, 64],
        [12, 64],
        [15, 64],
        [9, 3],
        [10, 3],
        [-1, 0],
    ]
    return dict(
        online=1,
        hart=0,
        status=None,
        hwcap=0xFFFFFFFF,
        mask_bytes=128,
        isa=(dt["isa"] + "\0").encode().hex(),
        extensions=("\0".join(dt["isa_extensions"]) + "\0").encode().hex(),
        blocks=["00000040"] * 3,
        mmu=b"riscv,sv39\0".hex(),
        cpuinfo=b"isa : rv64imafdcv\n".hex(),
        all=dict(rc=0, errno=0, bytes=0, pairs=pairs),
        pinned=dict(rc=0, errno=0, bytes=128, pairs=deepcopy(pairs)),
    )


@pytest.mark.parametrize(
    "fault",
    ["b60", "e1", "DT tokens", "BE32", "mask bytes", "hart disagreement", "ENOSYS"],
)
def test_discovery(fault: str) -> None:
    """Each missing requirement fails even with a fast misalignment answer."""
    row = discovery()
    assert "ssnpm" in linux.discovery(row)["isa"]
    for key in ("all", "pinned"):
        pairs = row[key]["pairs"]
        if fault == "b60":
            pairs[1][1] &= 0xFFFFFFFF
        if fault == "e1":
            pairs[2][1] &= ~2
        if fault == "ENOSYS":
            row[key]["errno"] = 38
    if fault == "DT tokens":
        row["extensions"] = (
            bytes.fromhex(row["extensions"]).replace(b"ssnpm", b"xssnpm").hex()
        )
    if fault == "BE32":
        row["blocks"][1] = "00000020"
    if fault == "mask bytes":
        row["pinned"]["bytes"] = 1024
    if fault == "hart disagreement":
        row["pinned"]["pairs"][3][1] = 128
    with pytest.raises(AssertionError, match=fault):
        linux.discovery(row)


def test_side_build_is_opt_in() -> None:
    """Keep profile objects and the launcher out of the scalar discovery build."""
    package = (linux.SRC.parent / "frost-stress.mk").read_text()
    assert "frost_rva23" not in package and "rva23u64" not in package
    assert "-march=rv64gc -mabi=lp64d -fno-tree-vectorize" in package
    with pytest.raises(AssertionError, match="scalar code"):
        linux.scan("10000: 00807557 vsetvli x10,x0,e16,m1,tu,mu", scalar=True)


def test_binary_checks() -> None:
    """Reject incorrect ABI, missing dynamic metadata and forbidden extensions."""
    text = """Class: ELF64
Data: 2's complement, little endian
Machine: RISC-V
Flags: 0x5, RVC, double-float ABI
Tag_RISCV_stack_align: 16-bytes
Type: DYN
INTERP [Requesting program interpreter: /lib/ld-musl-riscv64.so.1]
(NEEDED) Shared library: [libc.so]
(FLAGS_1) Flags: PIE"""
    loader = linux.LOADERS["musl"]
    linux.check_header(text, "pie", loader)
    for label, reason in (
        ("double-float", "ABI"),
        ("INTERP", "PT_INTERP"),
        ("(NEEDED)", "dynamic linkage"),
    ):
        with pytest.raises(AssertionError, match=reason):
            linux.check_header(text.replace(label, "missing"), "pie", loader)
    isa = 'Tag_RISCV_arch: "rv64i2p1_zic64b1p0_zvl256b1p0"'
    assert linux.architecture(isa) == {"i", "zic64b", "zvl256b"}
    for ext in ("zbc", "zfh", "zvfh", "zfbfmin", "h"):
        with pytest.raises(AssertionError, match="unexpected ISA"):
            linux.architecture(isa[:-1] + f'_{ext}1p0"')
    for op in ("0a001033 .word", "0a001033 clmul", "04200053 fadd.h"):
        with pytest.raises(AssertionError, match="forbidden instruction"):
            linux.scan("1000: " + op)
    with pytest.raises(AssertionError, match="Zvfh"):
        linux.scan(
            "0: c0817057 vsetivli x0,2,e16,m1,tu,mu\n4: 02841457 vfadd.vv v8,v8,v8"
        )
    with pytest.raises(AssertionError, match="scalar code"):
        linux.scan("0: 0203e407 .word 0x0203e407", scalar=True)


@pytest.mark.parametrize("compiler", linux.COMPILERS)
def test_literal_profile(compiler: str, tmp_path: Path) -> None:
    """Compile C and assembly with the literal flag for both target drivers."""
    if not shutil.which("riscv64-linux-gcc") and not os.getenv("CI"):
        pytest.skip("requires the pinned cross compilers")
    gcc = "riscv64-linux-gcc"
    root = subprocess.check_output(
        [gcc, "-print-sysroot"], text=True, timeout=10
    ).strip()
    driver = (
        [gcc]
        if compiler == "gcc"
        else [
            "/opt/llvm/bin/clang",
            "--no-default-config",
            "--target=riscv64-unknown-linux-musl",
            "--sysroot=" + root,
        ]
    )
    for part in ("payload.c", "ops.S", "state.S"):
        obj = tmp_path / (part + ".o")
        subprocess.run(
            [
                *driver,
                "-march=rva23u64",
                "-mabi=lp64d",
                "-fno-lto",
                "-O2",
                "-c",
                "-I" + str(linux.APP),
                str(linux.SRC / ("frost_rva23_" + part)),
                "-o",
                str(obj),
            ],
            check=True,
            timeout=30,
        )
        info = subprocess.check_output(
            ["riscv64-linux-readelf", "-hA", obj], text=True, timeout=15
        )
        linux.check_header(info, "object", linux.LOADERS["musl"])
        assert {"zvl128b", "v", "zcb", "zimop"} <= linux.architecture(info)
        dump = subprocess.check_output(
            ["riscv64-linux-objdump", "-dr", "-M", "no-aliases,numeric", obj],
            text=True,
            timeout=15,
        )
        assert linux.scan(dump)["instructions"]
        if part == "state.S":
            assert "00807557" in dump and "c103f357" in dump
            with pytest.raises(AssertionError, match="scalar code"):
                linux.scan("0: c22022f3 csrrs x5,0xc22,x0", scalar=True)


BASE = 0x10000
INVAL = 100


def fixture_records(root: Path) -> tuple[Path, list[dict[str, Any]]]:
    """Supply deterministic compiler cells and one successful guest transcript."""
    q = linux.q0
    doc: dict[str, Any] = dict(
        version=1,
        suite="rva23_u_exec",
        artifacts={},
        objects={},
        libc="musl",
        libraries={linux.LOADERS["musl"]: "123", "libc.so": "123"},
    )
    launcher = root / "frost_rva23_launch"
    launcher.write_bytes(b"scalar")
    doc["launcher"] = dict(sha256=linux.digest(launcher))
    info = discovery()
    info.update(
        kind="discovery",
        version=1,
        root="01",
        kernel=linux.debian_kernel.KERNEL_RELEASE.encode().hex(),
        launcher=linux.digest(launcher),
        vector_control=2,
        vector_policy="310a",
        firmware="03",
        config=["CONFIG_RISCV_ISA_V=y", "CONFIG_RISCV_ISA_SUPM=y"],
    )
    missing = root / "negative/missing"
    missing.parent.mkdir()
    missing.write_bytes(b"missing")
    doc["missing"] = linux.digest(missing)
    rows = [
        info,
        dict(
            kind="child",
            binary="negative/missing",
            id=0,
            status=127 << 8,
            exec_errno=2,
            bytes=4,
            maps=None,
            version=1,
        ),
    ]
    for combo in linux.MATRIX:
        name = "-".join(combo)
        (root / name).write_text(name)
        objects = [f"{name}.{part}.o" for part in ("payload", "ops", "probe")]
        for obj in objects:
            (root / obj).write_text(obj)
            doc["objects"][obj] = dict(sha256=linux.digest(root / obj))
        sha = linux.digest(root / name)
        doc["artifacts"][name] = dict(
            sha256=sha, sites=list(range(34)), inval=INVAL, objects=objects
        )
        maps = (
            f"{BASE:x}-{BASE + 0x3000:x} r-xp 00000000 00:03 1 /rva23/{name}\n"
            f"{BASE * 4:x}-{BASE * 4 + 0x1000:x} r-xp 00000000 00:03 2 /lib/libc.so\n"
        )
        rows.append(dict(kind="artifact", version=1, binary=name, digest=sha))
        for i in range(35):
            t = q.Trial(i)
            v = () if i in (8, 9, 34) else q.results(t)
            where = INVAL if i == 17 else i
            denial = (
                dict(signal=4, code=1, address=BASE + where, fault_pc=where)
                if i in linux.DENIED
                else dict(signal=0, code=0, address=0, fault_pc=0)
            )
            rows.append(
                dict(
                    kind="child",
                    version=1,
                    binary=name,
                    id=i,
                    maps=maps.encode().hex(),
                    libraries=[[b"libc.so".hex(), "123"]] if combo[2] == "pie" else [],
                    status=0,
                    bytes=1344,
                    checksum=linux.checksum(),
                    **denial,
                    error=0,
                    site=i,
                    raw=q.SITES[i],
                    arg=4096 if i in (10, 18) else t.operand,
                    other=(1 << 62 if i == 33 else 0),
                    policy=16 << 24,
                    results=(
                        b"".join(x.to_bytes(8, "little") for x in v)
                        + b"\xa5" * (8 * (129 - len(v)))
                    ).hex(),
                    blocks=q.memory(t).hex(),
                )
            )
    manifest = root / "build.json"
    manifest.write_text(json.dumps(doc))
    info["manifest"] = linux.digest(manifest)
    return manifest, rows


def test_guest_transcript(tmp_path: Path) -> None:
    """Exercise guest acceptance and reject wrong rows, provenance and faults."""
    manifest, rows = fixture_records(tmp_path)
    record_file = tmp_path / "run.jsonl"

    def verify() -> dict[str, Any]:
        record_file.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return linux.verify(manifest, record_file)

    report = verify()
    assert report["rows"] == 272
    by_requirement = report["by_requirement"]
    assert by_requirement["Zicntr"]["policy"] == "denied"
    assert by_requirement["Zihpm"]["executed"] == 0
    assert by_requirement["Zicbom"]["policy"] == "cbo.inval denied"
    assert by_requirement["Zicboz"]["policy"] == "allowed"
    denied = deepcopy(rows[36])
    denied.update(error=1, results="a5" * (129 * 8), blocks=linux.q0.INITIAL.hex())
    with pytest.raises(AssertionError, match="33 policy denied errno=1"):
        linux.validate_child(denied, {}, "static")
    denied["error"] = 38
    with pytest.raises(AssertionError, match="unavailable syscall"):
        linux.validate_child(denied, {}, "static")
    denied["blocks"] = "00" * 192
    with pytest.raises(AssertionError, match="denial canaries"):
        linux.validate_child(denied, {}, "static")
    for index, key, value, match in (
        (4, "id", 0, "duplicate"),
        (3, "bytes", 0, "child record"),
        (25, "signal", 4, "22 unexpected signal"),
        (32, "raw", 0x6201, "29 site"),
        (1, "exec_errno", 0, "missing interpreter"),
        (37, "checksum", 0, "C checksum"),
        (39, "libraries", [], "library identity"),
        (0, "vector_control", -1, "vector policy"),
    ):
        saved = rows[index][key]
        rows[index][key] = value
        with pytest.raises(AssertionError, match=match):
            verify()
        rows[index][key] = saved
    row = rows.pop(40)
    with pytest.raises(AssertionError, match="missing results"):
        verify()
    rows.insert(40, row)
    negative = rows.pop(1)
    with pytest.raises(AssertionError, match="missing interpreter"):
        verify()
    rows.insert(1, negative)
    clang = tmp_path / "clang-O2-static.payload.o"
    clang.write_bytes((tmp_path / "gcc-O2-static.payload.o").read_bytes())
    with pytest.raises(AssertionError, match="compiler object"):
        verify()


@pytest.mark.parametrize(
    "row,change,match",
    [
        (8, dict(signal=0, code=0, address=0, fault_pc=0), "8 expected policy denial"),
        (9, dict(signal=11), "9 expected policy denial"),
        (9, dict(code=2), "9 expected policy denial"),
        (17, dict(fault_pc=17), "17 expected policy denial"),
        (17, dict(signal=0, code=0, address=0, fault_pc=0), "17 expected policy"),
        (8, dict(address=BASE * 4 + 8), "8 denial address"),
        (9, dict(address=BASE + 10), "9 denial address"),
        # The same binary's executable mapping, one and two pages further on.
        (8, dict(address=BASE + 8 + 0x1000), "8 denial address"),
        (9, dict(address=BASE + 9 + 0x2000), "9 denial address"),
        (17, dict(address=BASE + INVAL + 0x1000), "17 denial address"),
        (8, dict(results="00" * (129 * 8)), "8 canary"),
        (17, dict(results="a5" * (129 * 8)), "17 result"),
        (9, dict(blocks="00" * 192), "9 memory"),
    ],
)
def test_denial_rows(
    tmp_path: Path, row: int, change: dict[str, Any], match: str
) -> None:
    """A policy row must trap at its own instruction with memory untouched."""
    _, rows = fixture_records(tmp_path)
    name = "-".join(linux.MATRIX[0])
    child = next(r for r in rows if r.get("binary") == name and r.get("id") == row)
    entry = dict(sites=list(range(34)), inval=INVAL)
    linux.validate_child(child, entry, "static")
    with pytest.raises(AssertionError, match=match):
        linux.validate_child(dict(child, **change), entry, "static")


@pytest.mark.parametrize(
    "maps,address,offset,accepted",
    [
        # A static binary and a PIE as the pinned kernel maps them.
        (("10000-15000 r-xp 00000000", "15000-17000 rw-p 00004000"), 0x10870, 0x870, 1),
        (("10000-15000 r-xp 00000000", "15000-17000 rw-p 00004000"), 0x11870, 0x870, 0),
        (
            (
                "2ab5da3000-2ab5da6000 r-xp 00000000",
                "2ab5da6000-2ab5da7000 r--p 00003000",
            ),
            0x2AB5DA491C,
            0x191C,
            1,
        ),
        # Headers mapped apart from the code: the base is still file offset 0.
        (
            ("10000-11000 r--p 00000000", "11000-13000 r-xp 00001000"),
            0x11870,
            0x1870,
            1,
        ),
        (
            ("10000-11000 r--p 00000000", "11000-13000 r-xp 00001000"),
            0x12870,
            0x1870,
            0,
        ),
        # Not executable, no file offset 0, or two candidates for it.
        (("10000-15000 r--p 00000000",), 0x10870, 0x870, 0),
        (("10000-15000 r-xp 00001000",), 0x10870, 0x870, 0),
        (("10000-15000 r-xp 00000000", "30000-31000 r--p 00000000"), 0x10870, 0x870, 0),
    ],
)
def test_denial_address(
    maps: tuple[str, ...], address: int, offset: int, accepted: int
) -> None:
    """The faulting address is the load base plus the object offset, nothing else."""
    text = "".join(f"{line} 00:03 1 /rva23/exec/cell\n" for line in maps)
    assert linux.at_object_offset(text, "cell", address, offset) == bool(accepted)


def test_denial_address_needs_the_same_file() -> None:
    """A second file with the binary's name cannot supply the faulting address."""
    text = (
        "10000-15000 r--p 00000000 00:03 1 /rva23/exec/cell\n"
        "20000-25000 r-xp 00001000 00:03 2 /tmp/cell\n"
    )
    assert not linux.at_object_offset(text, "cell", 0x20870, 0x10870)


@pytest.mark.parametrize(
    "expired,rc", [(True, -9), (True, 0), (False, 124), (False, -15), (False, 0)]
)
def test_direct_supervision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expired: bool, rc: int
) -> None:
    """Wrapper status 124, termination and wall expiry are independent."""
    import rva23_qemu as qemu

    class Child:
        returncode = rc
        waits = 0

        def wait(self, timeout: int) -> int:
            self.waits += 1
            if expired and self.waits == 1:
                raise subprocess.TimeoutExpired("qemu", timeout)
            return rc

        def terminate(self) -> None:
            assert expired

    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: Child())
    result = qemu.supervise(tmp_path, "on")
    assert result["timeout"] == expired
    assert result["signal"] == (-rc if rc < 0 else None)
    assert result["exit"] == (rc if rc >= 0 else None)
    assert result["argv"][0] == "/usr/local/bin/qemu-system-riscv64"


def test_both_emulator_outcomes_survive_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An on-leg timeout and an off-leg exit must both precede adjudication."""
    import rva23_qemu as qemu

    calls: list[str] = []

    def supervise(out: Path, leg: str) -> dict[str, Any]:
        calls.append(leg)
        for name in ("console", "stderr"):
            (out / name).write_text("incomplete")
        return dict(
            exit=None if leg == "on" else 124,
            signal=9 if leg == "on" else None,
            timeout=leg == "on",
        )

    monkeypatch.setattr(qemu, "stage", lambda *args: dict(pair="0" * 32))
    monkeypatch.setattr(qemu, "supervise", supervise)
    with pytest.raises(AssertionError):
        qemu.run_pair(
            tmp_path / "build.json", tmp_path, tmp_path / "base", "sha256:" + "1" * 64
        )
    assert calls == ["on", "off"]
    for leg in calls:
        receipt = json.loads((tmp_path / leg / "receipt.json").read_bytes())
        assert receipt["timeout"] == (leg == "on") and "decode_error" in receipt
        assert receipt["exit"] == (124 if leg == "off" else None)
        assert receipt["signal"] == (9 if leg == "on" else None)
        assert receipt["lock"] == linux.digest(tmp_path / leg / "inputs.json")


@pytest.mark.parametrize("stage", ["off", "policy"])
def test_first_word_denial(stage: str) -> None:
    """A denial must belong to the identified PIE at the exact first word."""
    import rva23_qemu as qemu

    identity = "f" * 64
    entry = dict(sha256=identity, first=0x1220)
    name = "gcc-O2-pie"
    pc = 0x21220
    data = (
        f"pre 8 0 1 {pc}\nfirst 0 0 0 4 1 {pc} {pc} {0x00807557} " + "a5" * 1024 + "\n"
    )
    row = dict(
        stage=stage,
        cell=name,
        pid=8,
        elf=identity,
        exe=identity,
        start=1,
        release=2,
        end=3,
        signal=0,
        errno=0,
        status=0,
        timeout=0,
        libraries=[["loader", identity]],
        ticks=[1, 0, 0, 0, 2, 0, 0, 0],
        maps=f"21000-23000 r-xp 00001000 00:01 1 /rva23/{name}\n".encode().hex(),
        payload=data.encode().hex(),
        bytes=len(data),
    )
    qemu.cell(row, entry, {identity})
    for broken in (
        data.replace(f" {pc} {pc} ", f" {pc + 4} {pc} "),
        data.replace(" 4 1 ", " 4 2 "),
        data.replace("a5", "a4", 1),
        data.replace(str(0x00807557), str(0x00807553)),
    ):
        with pytest.raises(AssertionError):
            qemu.cell(
                dict(row, payload=broken.encode().hex(), bytes=len(broken)),
                entry,
                {identity},
            )
    with pytest.raises(AssertionError):
        qemu.cell(row, dict(entry, first=0x1224), {identity})


IDENTITY = "f" * 64
NONCE = "0123456789abcdef" * 2
TIMEBASE = 100000000
ENTRY = dict(sha256=IDENTITY, first=0x1220)


def stage_row(name: str, stage: str, pid: int, payload: str) -> dict[str, Any]:
    """Return a finished child whose one mapping holds the first vector word."""
    pie = name.endswith("-pie")
    mapping = "21000-23000 r-xp 00001000" if pie else "1000-3000 r-xp 00000000"
    return dict(
        stage=stage,
        cell=name,
        pid=pid,
        elf=IDENTITY,
        exe=IDENTITY,
        start=1,
        release=2,
        end=3,
        signal=0,
        errno=0,
        status=0,
        timeout=0,
        libraries=[["loader", IDENTITY]] if pie else [],
        ticks=[1, 0, 0, 0, 2, 0, 0, 0],
        maps=f"{mapping} 00:01 1 /rva23/{name}\n".encode().hex(),
        payload=payload.encode().hex(),
        bytes=len(payload),
    )


def site(name: str) -> int:
    """Give the address of the first vector word in ``stage_row``'s mapping."""
    return 0x21220 if name.endswith("-pie") else 0x1220


def policy_row(
    name: str, pid: int, hwcap: int = 0, control: int = 1, ran: bool = False
) -> dict[str, Any]:
    """Return a V-off exec whose first vector word raises SIGILL."""
    pc = site(name)
    outcome = "16 32 7 0 0 0 0" if ran else f"0 0 0 4 1 {pc} {pc}"
    data = "00" if ran else "a5"
    payload = (
        f"pre {pid} {hwcap} {control} {pc}\n"
        f"first {outcome} {0x00807557} " + data * 1024 + "\n"
    )
    return stage_row(name, "policy", pid, payload)


def boot_records(qemu: Any) -> list[dict[str, Any]]:
    """Return the launcher's records for one deployed boot, without ``seq``."""
    pairs = [[3, 1], [4, 1 << 49 | 4], [16, 0], [6, 64], [12, 64], [15, 64]]
    pairs += [[9, 0], [10, 0], [-1, 0], [0, 0], [1, 0], [2, 0]]
    platform: dict[str, Any] = dict(
        version=2,
        timebase=TIMEBASE.to_bytes(4, "big").hex(),
        hwcap=1 << 21,
        root="01",
        firmware="02",
        vector_control=2,
        hart=0,
        online=1,
        launcher="e" * 64,
        kernel=linux.debian_kernel.KERNEL_RELEASE.encode().hex(),
        mask_bytes=128,
        all=dict(rc=0, errno=0, bytes=0, pairs=pairs),
        pinned=dict(rc=0, errno=0, bytes=128, pairs=deepcopy(pairs)),
        vector_policy=b"1\n".hex(),
        tag_policy=b"0\n".hex(),
        extensions=b"i\0v\0".hex(),
        config=["CONFIG_RISCV_ISA_V=y", "CONFIG_RISCV_ISA_SUPM=y"],
    )
    rows: list[dict[str, Any]] = [dict(stage="discovery", platform=platform)]
    pid = 100
    for name in qemu.CELLS:
        for stage in ("active", "policy", "fresh", "default", "inherit"):
            pid += 1
            rows.append(
                policy_row(name, pid)
                if stage == "policy"
                else dict(stage=stage, cell=name, pid=pid)
            )
    for name in qemu.CELLS[1::2]:
        missing = (
            "Error loading shared library libstatefixture.so: "
            f"No such file or directory (needed by /{name})\n"
        )
        attempts = [
            [
                kind,
                7,
                127 << 8 if kind else 0,
                *((4, 2, 0) if kind == 1 else (0, 0, 1)),
                missing.encode().hex() if kind == 2 else "",
            ]
            for kind in (0, 1, 0, 0, 2, 0, 0)
        ]
        rows.append(dict(stage="loader", cell=name, attempts=attempts))
    rows.append(dict(stage="terminal", failed=0))
    return rows


def check_boot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    edit: Callable[[list[dict[str, Any]]], object],
    mode: str = "deployed",
    nonce: str = NONCE,
) -> dict[str, Any]:
    """Verify an edited boot, running the real cell check on the V-off cells."""
    import rva23_qemu as qemu

    audit = dict(
        artifacts={name: ENTRY for name in qemu.CELLS},
        libraries={"libc.so": IDENTITY},
    )
    data = dict(libc="musl", fixture=IDENTITY, launcher="e" * 64)
    monkeypatch.setattr(qemu, "bundle", lambda manifest: (data, audit))
    real_cell = qemu.cell

    def cell(
        row: dict[str, Any], entry: Any, libraries: set[str], timebase: int
    ) -> None:
        assert timebase == TIMEBASE
        if row["stage"] == "policy":
            real_cell(row, entry, libraries, timebase)

    monkeypatch.setattr(qemu, "cell", cell)
    manifest = tmp_path / "build.json"
    manifest.write_text("{}")
    rows = boot_records(qemu)
    rows[0]["platform"]["manifest"] = linux.digest(manifest)
    edit(rows)
    records = tmp_path / "state.jsonl"
    records.write_text(
        "".join(
            json.dumps(
                dict(
                    row,
                    seq=seq,
                    mode=mode,
                    run=f"{NONCE}-{mode}",
                    manifest=linux.digest(manifest),
                )
            )
            + "\n"
            for seq, row in enumerate(rows)
        )
    )
    return qemu.verify_single_boot(manifest, records, nonce)


def test_single_boot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One V-on boot passes with its 46 records and no emulator-only row."""
    report = check_boot(tmp_path, monkeypatch, lambda rows: None)
    assert report == dict(suite="rva23_u_state", run=NONCE + "-deployed", records=46)


def replace(rows: list[dict[str, Any]], **changes: Any) -> None:
    """Rebuild the first V-off cell, whose record follows its active one."""
    rows[2] = policy_row(rows[2]["cell"], rows[2]["pid"], **changes)


def platform(rows: list[dict[str, Any]], **changes: Any) -> None:
    """Change the discovery record's platform fields."""
    rows[0]["platform"].update(changes)


def no_hwprobe_v(rows: list[dict[str, Any]]) -> None:
    """Take V out of both hwprobe answers."""
    for key in ("all", "pinned"):
        rows[0]["platform"][key]["pairs"][1][1] &= ~4


def emulator_control(rows: list[dict[str, Any]]) -> None:
    """Add the row that only the emulator's V-on leg prints."""
    rows.insert(1, dict(stage="disabled", rc=-1, errno=22, mode_after=0))


@pytest.mark.parametrize(
    "edit,match",
    [
        (lambda rows: replace(rows, hwcap=1 << 21), None),
        (lambda rows: replace(rows, control=2), None),
        (lambda rows: replace(rows, ran=True), None),
        (lambda rows: rows.pop(2), None),
        (lambda rows: rows.pop(1), None),
        (lambda rows: rows.pop(-2), None),
        (lambda rows: rows.insert(2, dict(rows[2])), None),
        (lambda rows: rows.pop(), None),
        (lambda rows: rows[-1].update(failed=1), None),
        (lambda rows: platform(rows, hwcap=0), "launcher HWCAP"),
        (lambda rows: platform(rows, timebase="00000000"), "timebase"),
        (lambda rows: platform(rows, root=None), "provenance"),
        (lambda rows: platform(rows, tag_policy=b"1".hex()), None),
        (no_hwprobe_v, None),
        (emulator_control, "emulator-only row"),
    ],
    ids=[
        "child-hwcap-has-v",
        "child-control-not-off",
        "child-ran-vector",
        "no-policy-record",
        "no-state-record",
        "no-loader-record",
        "two-policy-records",
        "no-terminal",
        "failed-terminal",
        "launcher-hwcap-lacks-v",
        "no-timebase",
        "no-root",
        "tagging-disabled",
        "hwprobe-lacks-v",
        "emulator-control-row",
    ],
)
def test_single_boot_rejects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    edit: Callable[[list[dict[str, Any]]], object],
    match: str | None,
) -> None:
    """A missing or wrong V-off control, or a missing record, fails the boot."""
    with pytest.raises(AssertionError, match=match):
        check_boot(tmp_path, monkeypatch, edit)


def test_single_boot_binds_the_boot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Records of another boot, or of an emulator leg, do not count."""
    with pytest.raises(AssertionError, match="nonce"):
        check_boot(tmp_path, monkeypatch, lambda rows: None, nonce="0" * 32)
    with pytest.raises(AssertionError, match="run"):
        check_boot(tmp_path, monkeypatch, lambda rows: None, mode="qemu-on")


def test_first_use_window_scales_with_timebase() -> None:
    """The trace window and the first-use limit follow the guest's timebase."""
    import rva23_qemu as qemu

    name = "gcc-O2-static"
    pc = site(name)
    payload = (
        f"pre 8 {1 << 21} 2 {pc}\n"
        f"first 16 32 7 0 0 {pc} {pc} {0x00807557} " + "00" * 1024 + "\n"
    )
    # The trap is 10 ms after the clock pair at TIMEBASE, 100 ms at 10 MHz.
    trace = (
        "# entries-in-buffer/entries-written: 1/1\n"
        " a-8 [000] 5.010001: riscv_v_first_use_handler <-do_trap_insn_illegal\n"
    )
    row = stage_row(name, "fresh", 8, payload)
    row.update(
        ticks=[1, 30, 200, 300, 1000100, 1000200, 1000300, 1000400],
        mono=[10, 5000000000, 20],
        previous=0,
        trace=trace.encode().hex(),
    )
    qemu.cell(row, ENTRY, set(), TIMEBASE)
    with pytest.raises(AssertionError, match="first use"):
        qemu.cell(row, ENTRY, set())
    late = dict(row, ticks=[*row["ticks"][:-1], 200 + 25 * TIMEBASE + 1])
    with pytest.raises(AssertionError, match="first-use timeout"):
        qemu.cell(late, ENTRY, set(), TIMEBASE)


@pytest.mark.parametrize(
    "arguments,message",
    [
        (["--suite", "rva23_u_exec", "--single-boot"], "--single-boot applies to"),
        (["--suite", "rva23_u_state", "--nonce", NONCE], "--nonce needs"),
    ],
)
def test_single_boot_options(arguments: list[str], message: str) -> None:
    """The single-boot options name only the state suite."""
    result = subprocess.run(
        [
            sys.executable,
            str(linux.ROOT / "tests/rva23_linux.py"),
            "verify",
            "--manifest",
            "build.json",
            "--records",
            "run.jsonl",
            *arguments,
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 2 and message in result.stderr, result.stderr
