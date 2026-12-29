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


def _loader_record(
    name: str,
    libc: str = "musl",
    *,
    root_path: str = "/tmp/rva23-1",
    loader_sha: str = IDENTITY,
    fixture_sha: str = IDENTITY,
    pie_sha: str = IDENTITY,
    twin_sha: str = IDENTITY,
    extra_dso_msg: str = "",
) -> dict[str, Any]:
    """Return a valid loader-control record with staged root files and live maps."""
    twin = name.removesuffix("-pie") + "-static"
    ld_path = linux.LOADERS[libc]
    missing = (
        (
            "Error loading shared library libstatefixture.so: "
            f"No such file or directory (needed by /{name})\n"
        )
        if libc == "musl"
        else (
            f"/{name}: error while loading shared libraries: libstatefixture.so: "
            "cannot open shared object file: No such file or directory\n"
        )
    ) + extra_dso_msg
    root_files = [[ld_path.encode().hex(), loader_sha]]
    if libc == "glibc":
        root_files.append([b"/lib/libc.so.6".hex(), loader_sha])
    root_files.extend(
        [
            [b"/lib/libstatefixture.so".hex(), fixture_sha],
            [f"/{name}".encode().hex(), pie_sha],
            [f"/{twin}".encode().hex(), twin_sha],
        ]
    )
    checks = []
    for idx, kind in enumerate((0, 1, 0, 0, 2, 0, 0)):
        pid = 500 + idx
        if kind == 0:
            is_twin = idx in (2, 5)
            bin_name = twin if is_twin else name
            exe_sha = twin_sha if is_twin else pie_sha
            maps_lines = [f"21000-23000 r-xp 00000000 00:01 1 {root_path}/{bin_name}"]
            libs = []
            if not is_twin:
                for path, sha in root_files[:-2]:
                    decoded = bytes.fromhex(path).decode()
                    full = f"{root_path}{decoded}"
                    maps_lines.append(f"31000-33000 r-xp 00000000 00:01 2 {full}")
                    libs.append([full.encode().hex(), sha])
            obs: dict[str, Any] | None = dict(
                maps=("\n".join(maps_lines) + "\n").encode().hex(),
                libraries=libs,
                exe=exe_sha,
            )
        else:
            obs = None
        attempt = [
            kind,
            pid,
            127 << 8 if kind else 0,
            *((4, 2, 0) if kind == 1 else (0, 0, 1)),
            missing.encode().hex() if kind == 2 else "",
        ]
        checks.append(dict(kind=kind, pid=pid, obs=obs, attempt=attempt))
    return dict(
        stage="loader",
        cell=name,
        root=root_path.encode().hex(),
        root_files=root_files,
        checks=checks,
    )


def boot_records(
    qemu: Any,
    *,
    libc: str = "musl",
    mode: str = "deployed",
    timebase: int = TIMEBASE,
) -> list[dict[str, Any]]:
    """Return launcher records for one deployed or QEMU leg, without ``seq``."""
    on = mode in ("deployed", "qemu-on")
    hw_ext0 = (1 << 49) | (4 if on else 0)
    pairs = [[3, 1], [4, hw_ext0], [16, 0], [6, 64], [12, 64], [15, 64]]
    pairs += [[9, 0], [10, 0], [-1, 0], [0, 0], [1, 0], [2, 0]]
    platform: dict[str, Any] = dict(
        version=2,
        timebase=timebase.to_bytes(4, "big").hex(),
        hwcap=(1 << 21) if on else 0,
        root="01",
        firmware="02",
        vector_control=2 if on else -1,
        hart=0,
        online=1,
        launcher="e" * 64,
        kernel=linux.debian_kernel.KERNEL_RELEASE.encode().hex(),
        mask_bytes=128,
        all=dict(rc=0, errno=0, bytes=0, pairs=pairs),
        pinned=dict(rc=0, errno=0, bytes=128, pairs=deepcopy(pairs)),
        vector_policy=b"1\n".hex(),
        tag_policy=b"0\n".hex(),
        extensions=(b"i\0v\0" if on else b"i\0").hex(),
        config=["CONFIG_RISCV_ISA_V=y", "CONFIG_RISCV_ISA_SUPM=y"],
    )
    rows: list[dict[str, Any]] = [dict(stage="discovery", platform=platform)]
    if mode == "qemu-on":
        rows.append(dict(stage="disabled", rc=-1, errno=22, mode_after=0))
    pid = 100
    stages = ("active", "policy", "fresh", "default", "inherit") if on else ("off",)
    for name in qemu.CELLS:
        for stage in stages:
            pid += 1
            rows.append(
                policy_row(name, pid)
                if stage == "policy"
                else dict(stage=stage, cell=name, pid=pid)
            )
    for idx, name in enumerate(qemu.CELLS[1::2], start=1):
        rows.append(
            _loader_record(name, libc=libc, root_path=f"/tmp/rva23-{idx * 2 - 1}")
        )
    rows.append(dict(stage="terminal", failed=0))
    return rows


def check_boot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    edit: Callable[[list[dict[str, Any]]], object],
    mode: str = "deployed",
    nonce: str = NONCE,
    vlenb: int = 32,
) -> dict[str, Any]:
    """Verify an edited boot, running the real cell check on the V-off cells."""
    import rva23_qemu as qemu

    audit = dict(
        artifacts={name: ENTRY for name in qemu.CELLS},
        libraries={linux.LOADERS["musl"]: IDENTITY, "libc.so": IDENTITY},
    )
    data = dict(libc="musl", fixture=IDENTITY, launcher="e" * 64)
    monkeypatch.setattr(qemu, "bundle", lambda manifest: (data, audit))
    real_cell = qemu.cell

    def cell(
        row: dict[str, Any],
        entry: Any,
        libraries: set[str],
        timebase: int,
        expected_vlenb: int,
        *,
        matrix_state: bool,
    ) -> None:
        assert timebase == TIMEBASE
        assert expected_vlenb == vlenb
        if row["stage"] == "policy":
            real_cell(
                row,
                entry,
                libraries,
                timebase,
                expected_vlenb,
                matrix_state=matrix_state,
            )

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


@pytest.mark.parametrize("vlenb", (16, 32, 64))
def test_single_boot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vlenb: int
) -> None:
    """One V-on boot passes with its 46 records and no emulator-only row."""
    extensions = b"i\0v\0" + b"".join(
        f"zvl{bits}b\0".encode()
        for bits in (32, 64, 128, 256, 512)
        if bits <= 8 * vlenb
    )
    report = check_boot(
        tmp_path,
        monkeypatch,
        lambda rows: platform(rows, extensions=extensions.hex()),
        vlenb=vlenb,
    )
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


@pytest.mark.parametrize("vlenb", (16, 32, 64))
def test_first_use_window_scales_with_timebase(vlenb: int) -> None:
    """The trace window and the first-use limit follow the guest's timebase."""
    import rva23_qemu as qemu

    name = "gcc-O2-static"
    pc = site(name)
    payload = (
        f"pre 8 {1 << 21} 2 {pc}\n"
        f"first {vlenb // 2} {vlenb} {min(7, vlenb // 4)} 0 0 {pc} {pc} {0x00807557} "
        + "00" * (32 * vlenb)
        + "\n"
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
    qemu.cell(row, ENTRY, set(), TIMEBASE, vlenb)
    corrupt = payload.removesuffix("00\n") + "a5\n"
    with pytest.raises(AssertionError):
        qemu.cell(
            dict(row, payload=corrupt.encode().hex()), ENTRY, set(), TIMEBASE, vlenb
        )
    with pytest.raises(AssertionError, match="first use"):
        qemu.cell(row, ENTRY, set(), vlenb=vlenb)
    late = dict(row, ticks=[*row["ticks"][:-1], 200 + 25 * TIMEBASE + 1])
    with pytest.raises(AssertionError, match="first-use timeout"):
        qemu.cell(late, ENTRY, set(), TIMEBASE, vlenb)


@pytest.mark.parametrize("vlenb", (16, 32, 64))
def test_state_signal_register_bytes(vlenb: int) -> None:
    """Validate the descriptor and catch a corrupt byte at the end of the V file."""
    import struct

    import rva23_qemu as qemu

    sp, pc, orig = 0x1000, 0x2204, 0x8000
    mc, h = 304, 1080
    expected = qemu.owner_bytes(0, vlenb)
    vector_bytes = 32 * vlenb
    buf = bytearray(1152 + vector_bytes)
    struct.pack_into("<3i", buf, 0, 10, 0, 0)
    struct.pack_into("<i", buf, 16, 42)
    struct.pack_into("<3Q", buf, mc, pc, 0, orig - 112)
    struct.pack_into("<3I", buf, h - 4, 0, 0x53465457, 56 + vector_bytes)
    buf[h + 8 : h + 48] = expected[8:48]
    struct.pack_into("<Q", buf, h + 48, sp + h + 56)
    buf[h + 56 : h + 56 + vector_bytes] = expected[304:]
    buf[mc + 256 : mc + 512] = expected[48:304]
    buf[mc + 512 : mc + 516] = expected[:4]
    trash = bytes(304) + b"\xff" * vector_bytes
    prefix = list(map(str, ("signal", 0, 42, sp, 0x9000, pc, 0x2200, 0x2210, orig)))
    qemu.frame([*prefix, buf.hex(), trash.hex(), expected.hex()], vlenb)
    buf[h + 55 + vector_bytes] ^= 1
    with pytest.raises(AssertionError):
        qemu.frame([*prefix, buf.hex(), trash.hex(), expected.hex()], vlenb)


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


_LITERAL_PRIMARY = {
    "musl": (
        "Error loading shared library libstatefixture.so: "
        "No such file or directory (needed by /gcc-O2-pie)"
    ),
    "glibc": (
        "/gcc-O2-pie: error while loading shared libraries: libstatefixture.so: "
        "cannot open shared object file: No such file or directory"
    ),
}


def _loader_attempts(
    cell: str,
    libc: str,
    dso_message: str | None = None,
    *,
    dso_override: list[Any] | None = None,
) -> list[list[Any]]:
    """Build a valid 7-attempt loader sequence with optional mutation of the DSO row."""
    msg = _LITERAL_PRIMARY[libc] + "\n" if dso_message is None else dso_message
    rows: list[list[Any]] = []
    for idx, kind in enumerate((0, 1, 0, 0, 2, 0, 0)):
        if kind == 2 and dso_override is not None:
            rows.append(list(dso_override))
        else:
            rows.append(
                [
                    kind,
                    100 + idx,
                    127 << 8 if kind else 0,
                    *((4, 2, 0) if kind == 1 else (0, 0, 1)),
                    msg.encode().hex() if kind == 2 else "",
                ]
            )
    return rows


@pytest.mark.parametrize("libc", ["musl", "glibc"])
def test_loader_attempts_accept_valid_controls(libc: str) -> None:
    """Both literal C-locale loader formats pass, plus constrained musl relocations."""
    import rva23_qemu as qemu

    cell = "gcc-O2-pie"
    assert qemu.expected_loader_diagnostic(cell, libc) == _LITERAL_PRIMARY[libc]
    qemu.verify_loader_attempts(cell, libc, _loader_attempts(cell, libc))
    if libc == "musl":
        reloc = (
            _LITERAL_PRIMARY[libc]
            + "\nError relocating /gcc-O2-pie: state_ready: symbol not found\n"
        )
        qemu.verify_loader_attempts(cell, libc, _loader_attempts(cell, libc, reloc))


@pytest.mark.parametrize("libc", ["musl", "glibc"])
@pytest.mark.parametrize(
    "case,expected_reason",
    [
        ("eof-no-witness-no-stderr", "exec witness"),
        ("eof-witness-no-stderr", "truncated"),
        ("eof-stderr-no-witness", "exec witness"),
        ("execve-enoent-no-stderr", "execve error packet"),
        ("execve-enoent-with-witness-and-stderr", "execve error packet"),
        ("preexec-packet-126", "pre-exec error packet"),
        ("preexec-packet-127-with-stderr", "pre-exec error packet"),
        ("execve-eacces", "execve error packet"),
        ("execve-enoexec", "execve error packet"),
        ("wrong-soname", "diagnostic mismatch"),
        ("exact-soname-eacces", "diagnostic mismatch"),
        ("exact-soname-wrong-elf", "diagnostic mismatch"),
        ("truncated-no-newline", "truncated"),
        ("truncated-mid-message", "truncated"),
        ("invalid-hex", "hex"),
        ("odd-hex", "hex"),
        ("invalid-utf8", "encoding"),
        ("wrong-secondary-symbol-or-extra-line", "extra glibc|secondary musl"),
        ("wrong-secondary-binary", "extra glibc|secondary musl"),
        ("constructor-marker-in-stderr", "extra glibc|secondary musl"),
        ("wrong-requesting-binary", "diagnostic mismatch"),
        ("signal-sigkill", "normal exit 127"),
        ("signal-sigalrm-timeout", "normal exit 127"),
        ("signal-sigsegv", "normal exit 127"),
        ("exit-124-timeout", "normal exit 127"),
        ("exit-126-setup", "normal exit 127"),
        ("exit-1-generic", "normal exit 127"),
        ("bool-events", "attempt fields"),
        ("bool-why", "attempt fields"),
    ],
)
def test_loader_dso_rejection_fixtures(
    libc: str, case: str, expected_reason: str
) -> None:
    """Every unrelated exec failure, wrong diagnostic, truncation or signal fails."""
    import rva23_qemu as qemu

    cell = "gcc-O2-pie"
    primary = _LITERAL_PRIMARY[libc]
    valid_hex = (primary + "\n").encode().hex()
    override: list[Any]
    if case == "eof-no-witness-no-stderr":
        override = [2, 104, 127 << 8, 0, 0, 0, ""]
    elif case == "eof-witness-no-stderr":
        override = [2, 104, 127 << 8, 0, 0, 1, ""]
    elif case == "eof-stderr-no-witness":
        override = [2, 104, 127 << 8, 0, 0, 0, valid_hex]
    elif case == "execve-enoent-no-stderr":
        override = [2, 104, 127 << 8, 4, 2, 0, ""]
    elif case == "execve-enoent-with-witness-and-stderr":
        override = [2, 104, 127 << 8, 4, 2, 1, valid_hex]
    elif case == "preexec-packet-126":
        override = [2, 104, 126 << 8, 8, 2, 0, ""]
    elif case == "preexec-packet-127-with-stderr":
        override = [2, 104, 127 << 8, 8, 2, 1, valid_hex]
    elif case == "execve-eacces":
        override = [2, 104, 127 << 8, 4, 13, 0, ""]
    elif case == "execve-enoexec":
        override = [2, 104, 127 << 8, 4, 8, 0, ""]
    elif case == "wrong-soname":
        msg = primary.replace("libstatefixture.so", "libother.so") + "\n"
        override = [2, 104, 127 << 8, 0, 0, 1, msg.encode().hex()]
    elif case == "exact-soname-eacces":
        msg = primary.replace("No such file or directory", "Permission denied") + "\n"
        override = [2, 104, 127 << 8, 0, 0, 1, msg.encode().hex()]
    elif case == "exact-soname-wrong-elf":
        msg = (
            primary.replace("No such file or directory", "wrong ELF class: ELFCLASS32")
            + "\n"
        )
        override = [2, 104, 127 << 8, 0, 0, 1, msg.encode().hex()]
    elif case == "truncated-no-newline":
        override = [2, 104, 127 << 8, 0, 0, 1, primary.encode().hex()]
    elif case == "truncated-mid-message":
        override = [2, 104, 127 << 8, 0, 0, 1, primary[:24].encode().hex()]
    elif case == "invalid-hex":
        override = [2, 104, 127 << 8, 0, 0, 1, "zz"]
    elif case == "odd-hex":
        override = [2, 104, 127 << 8, 0, 0, 1, "0a0"]
    elif case == "invalid-utf8":
        override = [2, 104, 127 << 8, 0, 0, 1, "fffe"]
    elif case == "wrong-secondary-symbol-or-extra-line":
        msg = (
            primary
            + "\nError relocating /gcc-O2-pie: unrelated_sym: symbol not found\n"
        )
        override = [2, 104, 127 << 8, 0, 0, 1, msg.encode().hex()]
    elif case == "wrong-secondary-binary":
        msg = (
            primary
            + "\nError relocating /clang-O3-pie: state_ready: symbol not found\n"
        )
        override = [2, 104, 127 << 8, 0, 0, 1, msg.encode().hex()]
    elif case == "constructor-marker-in-stderr":
        msg = primary + "\npre 104 0 2 65536\n"
        override = [2, 104, 127 << 8, 0, 0, 1, msg.encode().hex()]
    elif case == "wrong-requesting-binary":
        msg = primary.replace("/gcc-O2-pie", "/clang-O2-pie") + "\n"
        override = [2, 104, 127 << 8, 0, 0, 1, msg.encode().hex()]
    elif case == "signal-sigkill":
        override = [2, 104, 9, 0, 0, 1, valid_hex]
    elif case == "signal-sigalrm-timeout":
        override = [2, 104, 14, 0, 0, 1, valid_hex]
    elif case == "signal-sigsegv":
        override = [2, 104, 11, 0, 0, 1, valid_hex]
    elif case == "exit-124-timeout":
        override = [2, 104, 124 << 8, 0, 0, 1, valid_hex]
    elif case == "exit-126-setup":
        override = [2, 104, 126 << 8, 0, 0, 1, valid_hex]
    elif case == "exit-1-generic":
        override = [2, 104, 1 << 8, 0, 0, 1, valid_hex]
    elif case == "bool-events":
        override = [2, 104, 127 << 8, 0, 0, True, valid_hex]
    elif case == "bool-why":
        override = [2, 104, 127 << 8, 0, False, 1, valid_hex]
    else:
        raise AssertionError(case)

    attempts = _loader_attempts(cell, libc, dso_override=override)
    with pytest.raises(AssertionError, match=expected_reason):
        qemu.verify_loader_attempts(cell, libc, attempts)


@pytest.mark.parametrize(
    ("old", "new", "field"),
    (
        ("21000-23000", "unmapped-23000", "addresses"),
        ("21000-23000", "23000-21000", "addresses"),
        ("r-xp", "rx--", "permissions"),
        ("00000000", "0x00000000", "offset"),
        ("00:01", "0t:01", "device"),
        (" 1 ", " -1 ", "inode"),
    ),
)
def test_loader_maps_rejects_malformed_fields(old: str, new: str, field: str) -> None:
    """Malformed map evidence cannot qualify an otherwise executable path."""
    import rva23_qemu as qemu

    line = "21000-23000 r-xp 00000000 00:01 1 /rva23/bin"
    assert old in line
    with pytest.raises(AssertionError, match=f"malformed maps {field}"):
        qemu._parse_proc_maps(line.replace(old, new, 1))


def test_loader_maps_preserves_space_in_file_names() -> None:
    """Parse file, anonymous and named kernel maps with ordinary Linux fields."""
    import rva23_qemu as qemu

    maps = (
        "1000-2000 r--s 00001000 02:03 123 /rva23/mapped file.so\n"
        "2000-3000 rw-p 00000000 00:00 0\n"
        "3000-4000 r-xp 00000000 00:00 0 [vdso]\n"
    )
    assert qemu._parse_proc_maps(maps) == [("r--s", "/rva23/mapped file.so")]


@pytest.mark.parametrize(
    "mutation,match",
    [
        ("swapped-root-loader", "private root file identity"),
        ("swapped-live-lib-digest", "working control library path-digest mismatch"),
        ("host-root-lib-path", "library resolved outside private root"),
        ("swapped-live-exe-digest", "working control exe digest"),
        ("negative-reached-main", "negative loader control reached main"),
        ("mismatched-check-pid", "loader check identity"),
        ("invalid-maps-address", "malformed maps addresses"),
    ],
)
def test_loader_record_binds_private_root_and_live_maps(
    mutation: str, match: str
) -> None:
    """Good loader controls must bind private-root copies and live maps to the bundle."""
    import rva23_qemu as qemu

    cell = "gcc-O2-pie"
    audit = dict(
        artifacts={name: ENTRY for name in qemu.CELLS},
        libraries={linux.LOADERS["musl"]: IDENTITY, "libc.so": IDENTITY},
    )
    data = dict(libc="musl", fixture=IDENTITY, launcher="e" * 64)
    record = _loader_record(cell)
    qemu.verify_loader_record(record, data, audit)
    if mutation == "swapped-root-loader":
        record["root_files"][0][1] = "0" * 64
    elif mutation == "swapped-live-lib-digest":
        record["checks"][0]["obs"]["libraries"][0][1] = "0" * 64
    elif mutation == "host-root-lib-path":
        host_lib = b"/lib/ld-musl-riscv64.so.1".hex()
        record["checks"][0]["obs"]["libraries"][0][0] = host_lib
    elif mutation == "swapped-live-exe-digest":
        record["checks"][2]["obs"]["exe"] = "0" * 64
    elif mutation == "negative-reached-main":
        record["checks"][4]["obs"] = record["checks"][0]["obs"]
    elif mutation == "mismatched-check-pid":
        record["checks"][0]["pid"] = 999
    elif mutation == "invalid-maps-address":
        obs = record["checks"][0]["obs"]
        maps = bytes.fromhex(obs["maps"]).decode()
        obs["maps"] = maps.replace("21000-23000", "23000-21000", 1).encode().hex()
    with pytest.raises(AssertionError, match=match):
        qemu.verify_loader_record(record, data, audit)


@pytest.mark.parametrize(
    "defect,match",
    [
        ("swapped-path-digest-pair", "path-digest mismatch"),
        ("non-exec-lib-map", "not executable in maps"),
        ("static-twin-exec-dso", "static twin executable DSO mapping"),
    ],
)
def test_loader_record_distinct_digests_and_map_consistency(
    defect: str, match: str
) -> None:
    """Distinct audited digests catch path/digest swaps, non-exec maps, and static DSOs."""
    import rva23_qemu as qemu

    cell = "gcc-O2-pie"
    twin = "gcc-O2-static"
    loader_sha = "1" * 64
    fixture_sha = "3" * 64
    pie_sha = "4" * 64
    twin_sha = "5" * 64
    audit = dict(
        artifacts={
            **{name: ENTRY for name in qemu.CELLS},
            cell: dict(sha256=pie_sha, first=ENTRY["first"]),
            twin: dict(sha256=twin_sha, first=ENTRY["first"]),
        },
        libraries={linux.LOADERS["musl"]: loader_sha, "libc.so": loader_sha},
    )
    data = dict(libc="musl", fixture=fixture_sha, launcher="e" * 64)
    record = _loader_record(
        cell,
        loader_sha=loader_sha,
        fixture_sha=fixture_sha,
        pie_sha=pie_sha,
        twin_sha=twin_sha,
    )
    # Duplicate executable segments for the same DSO with the same digest remain valid.
    dup = deepcopy(record)
    dup["checks"][0]["obs"]["libraries"].append(
        list(dup["checks"][0]["obs"]["libraries"][0])
    )
    qemu.verify_loader_record(dup, data, audit)

    if defect == "swapped-path-digest-pair":
        libs = record["checks"][0]["obs"]["libraries"]
        libs[0][1], libs[1][1] = libs[1][1], libs[0][1]
    elif defect == "non-exec-lib-map":
        maps_text = bytes.fromhex(record["checks"][0]["obs"]["maps"]).decode()
        maps_text = maps_text.replace(
            "r-xp 00000000 00:01 2 /tmp/rva23-1/lib/ld-musl-riscv64.so.1",
            "r--p 00000000 00:01 2 /tmp/rva23-1/lib/ld-musl-riscv64.so.1",
            1,
        )
        record["checks"][0]["obs"]["maps"] = maps_text.encode().hex()
    elif defect == "static-twin-exec-dso":
        maps_text = bytes.fromhex(record["checks"][2]["obs"]["maps"]).decode()
        maps_text += (
            "41000-43000 r-xp 00000000 00:01 3 /tmp/rva23-1/lib/libstatefixture.so\n"
        )
        record["checks"][2]["obs"]["maps"] = maps_text.encode().hex()
    with pytest.raises(AssertionError, match=match):
        qemu.verify_loader_record(record, data, audit)


@pytest.mark.parametrize(
    "index,replacement",
    [
        (0, [0, 200, 1 << 8, 0, 0, 1, ""]),
        (0, [0, 200, 0, 0, 0, 0, ""]),
        (0, [0, 200, 0, 0, 0, 1, b"warn\n".hex()]),
        (1, [1, 201, 127 << 8, 0, 0, 0, ""]),
        (1, [1, 201, 127 << 8, 4, 13, 0, ""]),
        (1, [1, 201, 127 << 8, 4, 8, 0, ""]),
        (1, [1, 201, 127 << 8, 4, 2, 1, ""]),
        (1, [1, 201, 127 << 8, 4, 2, 0, b"err\n".hex()]),
        (1, [1, 201, 14, 4, 2, 0, ""]),
        (2, [0, 202, 127 << 8, 0, 0, 1, ""]),
        (5, [0, 205, 0, 4, 2, 0, ""]),
        (6, [0, 206, 0, 0, 0, 1, b"x".hex()]),
    ],
)
def test_loader_working_and_interp_controls_reject(
    index: int, replacement: list[Any]
) -> None:
    """Working controls and missing-interpreter ENOENT reject wrong stage evidence."""
    import rva23_qemu as qemu

    cell = "gcc-O2-pie"
    attempts = _loader_attempts(cell, "musl")
    attempts[index] = replacement
    with pytest.raises(AssertionError):
        qemu.verify_loader_attempts(cell, "musl", attempts)


def test_loader_attempts_reject_wrong_order() -> None:
    """Reordered or incomplete working/negative bracketing fails."""
    import rva23_qemu as qemu

    cell = "gcc-O2-pie"
    attempts = _loader_attempts(cell, "musl")
    for bad in (
        attempts[:-1],
        [attempts[0], attempts[4], *attempts[1:4], *attempts[5:]],
    ):
        with pytest.raises(AssertionError):
            qemu.verify_loader_attempts(cell, "musl", bad)


@pytest.mark.parametrize(
    "changes",
    [
        dict(exec_errno=13),
        dict(exec_errno=8),
        dict(exec_errno=None, bytes=0),
        dict(exec_errno=True),
        dict(bytes=True),
        dict(maps=None),
        dict(status=9),
        dict(status=14),
    ],
)
def test_exec_missing_interpreter_rejects_other_failures(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    """The v1 missing-interpreter record rejects non-ENOENT, EOF, missing maps, signals and bools."""
    manifest, rows = fixture_records(tmp_path)
    for key, value in changes.items():
        if value is None:
            rows[1].pop(key, None)
        else:
            rows[1][key] = value
    record_file = tmp_path / "run.jsonl"
    record_file.write_text("".join(json.dumps(row) + "\n" for row in rows))
    with pytest.raises(AssertionError, match="missing interpreter"):
        linux.verify(manifest, record_file)


def _make_campaign_slot(
    base: Path,
    monkeypatch: pytest.MonkeyPatch,
    qemu: Any,
    slot: str,
    libc: str,
    boot_id: str,
    nonce: str,
    *,
    slot_index: int = 1,
    mode: str = "single-boot",
    kernel_hex: str | None = None,
    root_hex: str = "01",
    firmware_hex: str = "03",
) -> dict[str, Any]:
    """Create valid exec and state bundles/transcripts for one campaign slot."""
    slot_dir = base / slot
    exec_dir = slot_dir / "exec"
    state_dir = slot_dir / "state"
    exec_dir.mkdir(parents=True)
    state_dir.mkdir(parents=True)

    exec_manifest, exec_rows = fixture_records(exec_dir)
    exec_doc = json.loads(exec_manifest.read_text())
    exec_doc["libc"] = libc
    if libc == "glibc":
        exec_doc["libraries"] = {linux.LOADERS["glibc"]: "123", "libc.so": "123"}
    exec_manifest.write_text(json.dumps(exec_doc))
    exec_rows[0]["manifest"] = linux.digest(exec_manifest)
    if kernel_hex is not None:
        exec_rows[0]["kernel"] = kernel_hex
    exec_rows[0]["root"] = root_hex
    exec_rows[0]["firmware"] = firmware_hex
    # Vary the synthetic PIE/runtime load base per boot so transcripts are distinct.
    old_base = f"{BASE:x}-{BASE + 0x3000:x}"
    new_base_val = BASE + 0x10000 * slot_index
    new_base = f"{new_base_val:x}-{new_base_val + 0x3000:x}"
    for row in exec_rows:
        if row.get("kind") == "child" and row.get("maps"):
            maps_text = bytes.fromhex(row["maps"]).decode().replace(old_base, new_base)
            row["maps"] = maps_text.encode().hex()
            if row["id"] in linux.DENIED:
                row["address"] = new_base_val + row["fault_pc"]
    exec_records = exec_dir / "run.jsonl"
    exec_records.write_text("".join(json.dumps(r) + "\n" for r in exec_rows))

    libraries = {linux.LOADERS[libc]: IDENTITY, "libc.so": IDENTITY}
    if libc == "glibc":
        libraries["libc.so.6"] = IDENTITY
    audit_path = state_dir / "audit.json"
    audit_path.write_text(
        json.dumps(
            dict(
                version=2,
                suite="rva23_u_state",
                libc=libc,
                artifacts={name: ENTRY for name in qemu.CELLS},
                libraries=libraries,
            )
        )
    )
    state_manifest = state_dir / "build.json"
    state_manifest.write_text(
        json.dumps(
            dict(
                version=2,
                suite="rva23_u_state",
                libc=libc,
                launcher="e" * 64,
                audit=linux.digest(audit_path),
                fixture=IDENTITY,
                cells={name: IDENTITY for name in qemu.CELLS},
            ),
            separators=(",", ":"),
        )
    )

    if mode == "single-boot":
        state_rows = boot_records(qemu, libc=libc, mode="deployed", timebase=TIMEBASE)
        state_rows[0]["platform"]["manifest"] = linux.digest(state_manifest)
        state_rows[0]["platform"]["root"] = root_hex
        state_rows[0]["platform"]["firmware"] = firmware_hex
        state_records = state_dir / "run.jsonl"
        state_records.write_text(
            "".join(
                json.dumps(
                    dict(
                        row,
                        seq=seq,
                        mode="deployed",
                        run=f"{nonce}-deployed",
                        manifest=linux.digest(state_manifest),
                    )
                )
                + "\n"
                for seq, row in enumerate(state_rows)
            )
        )
    else:
        state_records = _build_synthetic_pair(
            base,
            slot_dir,
            state_dir,
            state_manifest,
            audit_path,
            monkeypatch,
            qemu,
            libc,
            nonce,
            root_hex=root_hex,
            firmware_hex=firmware_hex,
        )

    return dict(
        slot=slot,
        libc=libc,
        boot_id=boot_id,
        nonce=nonce,
        exec=dict(
            manifest=str(exec_manifest.relative_to(base)),
            manifest_sha256=linux.digest(exec_manifest),
            records=str(exec_records.relative_to(base)),
            records_sha256=linux.digest(exec_records),
        ),
        state=dict(
            manifest=str(state_manifest.relative_to(base)),
            manifest_sha256=linux.digest(state_manifest),
            audit_sha256=linux.digest(audit_path),
            records=str(state_records.relative_to(base)),
            records_sha256=linux.digest(state_records),
        ),
    )


def _frame_console(raw: bytes, release: str) -> bytes:
    """Wrap raw state JSONL in the sequence-framed QEMU console protocol."""
    import base64
    import gzip

    encoded = base64.b64encode(gzip.compress(raw)).decode("ascii")
    chunks = [encoded[i : i + 64] for i in range(0, len(encoded), 64)]
    lines = [
        "OpenSBI v1.9\n",
        f"Linux version {release}\n",
        f"FDT {'a' * 64}  /sys/firmware/fdt\n",
        *[f"Q1 {idx} {chunk}\n" for idx, chunk in enumerate(chunks, start=1)],
        f"COUNT {len(chunks)}\n",
        f"END {linux.hashlib.sha256(raw).hexdigest()}  /tmp/data\n",
        "exit=0\n",
        "reboot: Power down\n",
    ]
    return "".join(lines).encode("utf-8")


def _build_synthetic_pair(
    base: Path,
    slot_dir: Path,
    state_dir: Path,
    state_manifest: Path,
    audit_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qemu: Any,
    libc: str,
    nonce: str,
    *,
    root_hex: str = "01",
    firmware_hex: str = "03",
    off_root_hex: Any = None,
    off_firmware_hex: Any = None,
    empty_leg: str | None = None,
) -> Path:
    """Build a complete synthetic pair directory verified by the real verify_pair()."""
    pair_dir = slot_dir / "pair"
    pair_dir.mkdir(parents=True)
    # Populate the files referenced by verify_pair().
    for name in ("frost_rva23_launch", "libstatefixture.so", *qemu.CELLS):
        (state_dir / name).write_bytes(name.encode("utf-8"))
    cells: dict[str, str] = {n: linux.digest(state_dir / n) for n in qemu.CELLS}
    fixture_sha = linux.digest(state_dir / "libstatefixture.so")
    data_obj: dict[str, Any] = dict(
        version=2,
        suite="rva23_u_state",
        libc=libc,
        launcher=linux.digest(state_dir / "frost_rva23_launch"),
        audit=linux.digest(audit_path),
        fixture=fixture_sha,
        cells=cells,
    )
    state_manifest.write_bytes(json.dumps(data_obj, separators=(",", ":")).encode())
    audit_obj = json.loads(audit_path.read_text())
    audit_obj["artifacts"] = {
        n: dict(sha256=cells[n], first=ENTRY["first"]) for n in qemu.CELLS
    }
    audit_obj["libraries"] = {
        linux.LOADERS[libc]: IDENTITY,
        "libc.so": IDENTITY,
        **({"libc.so.6": IDENTITY} if libc == "glibc" else {}),
    }
    audit_path.write_text(json.dumps(audit_obj))
    data_obj["audit"] = linux.digest(audit_path)
    state_manifest.write_bytes(json.dumps(data_obj, separators=(",", ":")).encode())

    images_dir = base / "_images"
    images_dir.mkdir(exist_ok=True)
    fw_src = images_dir / "fw_jump.bin"
    kern_src = images_dir / "Image-debian"
    root_src = images_dir / "rootfs.cpio"
    fw_src.write_bytes(b"fw")
    kern_src.write_bytes(b"kernel")
    root_bytes = b"BASE"
    root_src.write_bytes(root_bytes)
    monkeypatch.setattr(qemu, "IMAGE", images_dir)
    monkeypatch.setattr(qemu.kernel, "kernel_image", lambda: kern_src)

    shutil.copyfile(fw_src, pair_dir / "fw_jump.bin")
    shutil.copyfile(kern_src, pair_dir / "Image-debian")
    overlay = qemu.kernel.cpio_entry("rva23/pair", 0o100444, nonce.encode())
    overlay += qemu.kernel.cpio_entry("rva23-init", 0o100755, qemu.INIT.encode())
    for name in (
        "build.json",
        "audit.json",
        "frost_rva23_launch",
        "libstatefixture.so",
        *qemu.CELLS,
    ):
        overlay += qemu.kernel.cpio_entry(
            "rva23/" + name, 0o100755, (state_dir / name).read_bytes()
        )
    overlay += qemu.kernel.cpio_entry(qemu.kernel.CPIO_TRAILER, 0)
    (pair_dir / "initrd").write_bytes(root_bytes + overlay)

    inputs = dict(
        image="sha256:" + "1" * 64,
        version="QEMU emulator version 11.1.2",
        release=qemu.kernel.KERNEL_RELEASE,
        packages={
            p.filename: p.sha256
            for p in (qemu.kernel.KERNEL_PACKAGE, qemu.kernel.KERNEL_BASE_PACKAGE)
        },
        cells=data_obj["cells"],
        libc=libc,
        files=[qemu.file_info(state_manifest), qemu.file_info(root_src)],
        overlay=qemu.sha(overlay),
        cwd=str(pair_dir),
        init=qemu.sha(qemu.INIT.encode()),
        pair=nonce,
    )
    for leg, limit in qemu.LIMITS.items():
        leg_dir = pair_dir / leg
        leg_dir.mkdir()
        rows = boot_records(qemu, libc=libc, mode=f"qemu-{leg}", timebase=10000000)
        rows[0]["platform"]["manifest"] = linux.digest(state_manifest)
        rows[0]["platform"]["launcher"] = data_obj["launcher"]
        rows[0]["platform"]["root"] = (
            off_root_hex if leg == "off" and off_root_hex is not None else root_hex
        )
        rows[0]["platform"]["firmware"] = (
            off_firmware_hex
            if leg == "off" and off_firmware_hex is not None
            else firmware_hex
        )
        for row in rows:
            if row["stage"] == "policy":
                row["exe"] = row["elf"] = cells[row["cell"]]
                if row["cell"].endswith("-pie"):
                    row["libraries"] = [
                        ["loader", IDENTITY],
                        ["fixture", fixture_sha],
                    ]
            elif row["stage"] == "loader":
                name = row["cell"]
                twin = name.removesuffix("-pie") + "-static"
                replaced = _loader_record(
                    name,
                    libc=libc,
                    root_path=bytes.fromhex(row["root"]).decode(),
                    fixture_sha=fixture_sha,
                    pie_sha=cells[name],
                    twin_sha=cells[twin],
                )
                row.update(replaced)
        raw = (
            b""
            if empty_leg == leg
            else "".join(
                json.dumps(
                    dict(
                        row,
                        seq=seq,
                        mode=f"qemu-{leg}",
                        run=f"{nonce}-qemu-{leg}",
                        manifest=linux.digest(state_manifest),
                    )
                )
                + "\n"
                for seq, row in enumerate(rows)
            ).encode("utf-8")
        )
        (leg_dir / "run.jsonl").write_bytes(raw)
        (leg_dir / "console").write_bytes(
            _frame_console(raw, qemu.kernel.KERNEL_RELEASE)
        )
        (leg_dir / "stderr").write_bytes(b"")
        lock = dict(
            inputs=inputs,
            run=f"{nonce}-qemu-{leg}",
            mode=f"qemu-{leg}",
            cpu=qemu.sha(qemu.cpu(leg).encode()),
            argv=qemu.command(leg),
            limit=limit,
        )
        (leg_dir / "inputs.json").write_bytes(qemu.canonical(lock))
        receipt = dict(
            lock=linux.digest(leg_dir / "inputs.json"),
            exit=0,
            signal=None,
            timeout=False,
            argv=qemu.command(leg),
            start=1,
            end=2,
            logs={
                k: linux.digest(leg_dir / k) for k in ("console", "stderr", "run.jsonl")
            },
        )
        (leg_dir / "receipt.json").write_bytes(qemu.canonical(receipt))
    return pair_dir / "on" / "run.jsonl"


def _patch_campaign_state(monkeypatch: pytest.MonkeyPatch, qemu: Any) -> None:
    """Stub heavy bundle/cell checks while running the real transcript and loader verifiers."""

    def fake_bundle(manifest: Path) -> tuple[dict[str, Any], dict[str, Any]]:
        data = linux._load_strict_json(manifest)
        audit = linux._load_strict_json(manifest.parent / "audit.json")
        return data, audit

    real_cell = qemu.cell

    def fake_cell(
        row: dict[str, Any],
        entry: Any,
        libraries: set[str],
        timebase: int,
        vlenb: int,
        *,
        matrix_state: bool,
    ) -> None:
        if row["stage"] == "policy":
            real_cell(row, entry, libraries, timebase, vlenb, matrix_state=matrix_state)

    monkeypatch.setattr(qemu, "bundle", fake_bundle)
    monkeypatch.setattr(qemu, "cell", fake_cell)


def _slot_boot_id(index: int) -> str:
    """Return a deterministic lowercase UUID for campaign tests."""
    return f"00000000-0000-4000-8000-{index:012x}"


def _slot_nonce(index: int) -> str:
    """Return a deterministic 32-hex nonce for campaign tests."""
    return f"{index:032x}"


def test_campaign_single_boot_musl_and_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify musl-only and full dual-libc single-boot campaigns and CLI summary."""
    import rva23_qemu as qemu

    _patch_campaign_state(monkeypatch, qemu)
    musl_dir = tmp_path / "musl_only"
    musl_boots = [
        _make_campaign_slot(
            musl_dir,
            monkeypatch,
            qemu,
            f"musl-{i}",
            "musl",
            _slot_boot_id(i),
            _slot_nonce(i),
            slot_index=i,
        )
        for i in (1, 2)
    ]
    musl_campaign = musl_dir / "campaign.json"
    musl_campaign.write_text(
        json.dumps(
            dict(
                version=1,
                target="x3-rva23-non-h",
                libcs=["musl"],
                state_mode="single-boot",
                boots=musl_boots,
            )
        )
    )
    summary = linux.verify_campaign(musl_campaign)
    assert summary["status"] == "pass", summary["errors"]
    assert summary["full_dual_libc"] is False
    assert (
        summary["boots_checked"],
        summary["exec_passed"],
        summary["state_passed"],
    ) == (
        2,
        2,
        2,
    )
    assert summary["exec_rows"] == 544
    assert summary["state_records"] == 92
    assert summary["total_records"] == 2 * (290 + 46)
    strict = linux.verify_campaign(musl_campaign, require_full=True)
    assert strict["status"] == "fail" and any(
        "full dual-libc" in err for err in strict["errors"]
    )

    full_dir = tmp_path / "full"
    full_boots = [
        _make_campaign_slot(
            full_dir,
            monkeypatch,
            qemu,
            f"{libc}-{i}",
            libc,
            _slot_boot_id(idx),
            _slot_nonce(idx),
            slot_index=idx,
        )
        for idx, (libc, i) in enumerate(
            [("musl", 1), ("musl", 2), ("glibc", 1), ("glibc", 2)], start=1
        )
    ]
    full_campaign = full_dir / "campaign.json"
    full_campaign.write_text(
        json.dumps(
            dict(
                version=1,
                target="x3-rva23-non-h",
                libcs=["musl", "glibc"],
                state_mode="single-boot",
                boots=full_boots,
            )
        )
    )
    # Replace synthetic musl loader diagnostics with glibc ones for glibc slots.
    for boot in full_boots[2:]:
        state_path = full_dir / boot["state"]["records"]
        lines = [json.loads(line) for line in state_path.read_text().splitlines()]
        for row in lines:
            if row["stage"] == "loader":
                replaced = _loader_record(
                    row["cell"],
                    libc="glibc",
                    root_path=bytes.fromhex(row["root"]).decode(),
                )
                row.update(replaced)
        state_path.write_text("".join(json.dumps(r) + "\n" for r in lines))
        boot["state"]["records_sha256"] = linux.digest(state_path)
    full_campaign.write_text(
        json.dumps(
            dict(
                version=1,
                target="x3-rva23-non-h",
                libcs=["musl", "glibc"],
                state_mode="single-boot",
                boots=full_boots,
            )
        )
    )
    full_summary = linux.verify_campaign(full_campaign, require_full=True)
    assert full_summary["status"] == "pass", full_summary["errors"]
    assert full_summary["full_dual_libc"] is True
    assert full_summary["boots_checked"] == 4
    assert full_summary["exec_rows"] == 1088
    assert full_summary["state_records"] == 184

    # Exercise the CLI failure exit code (1) and JSON output without monkeypatches.
    cli = subprocess.run(
        [
            sys.executable,
            str(linux.ROOT / "tests/rva23_linux.py"),
            "verify-campaign",
            "--campaign",
            str(musl_campaign),
            "--require-full",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert cli.returncode == 1
    assert json.loads(cli.stdout)["status"] == "fail"


def test_campaign_paired_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Paired mode runs the real verify_pair(), extract(), transcript() and loader checks."""
    import rva23_qemu as qemu

    _patch_campaign_state(monkeypatch, qemu)
    boot = _make_campaign_slot(
        tmp_path,
        monkeypatch,
        qemu,
        "musl-1",
        "musl",
        _slot_boot_id(1),
        _slot_nonce(1),
        mode="paired",
    )
    campaign = tmp_path / "campaign.json"
    campaign.write_text(
        json.dumps(
            dict(
                version=1,
                target="qemu-virt",
                libcs=["musl"],
                state_mode="paired",
                boots=[boot],
            )
        )
    )
    summary = linux.verify_campaign(campaign)
    assert summary["status"] == "pass", summary["errors"]
    # on leg: 1 discovery + 1 disabled + 40 cell rows + 4 loader + 1 terminal = 47
    # off leg: 1 discovery + 8 off rows + 4 loader + 1 terminal = 14
    assert summary["state_records"] == 61


def test_campaign_paired_truncated_gzip_and_off_records_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Truncated paired gzip console returns JSON fail (API + CLI); off-leg path rejects."""
    import rva23_qemu as qemu

    _patch_campaign_state(monkeypatch, qemu)
    boot = _make_campaign_slot(
        tmp_path,
        monkeypatch,
        qemu,
        "musl-1",
        "musl",
        _slot_boot_id(1),
        _slot_nonce(1),
        mode="paired",
    )
    campaign = tmp_path / "campaign.json"

    # N4: state.records pointing at off/run.jsonl instead of on/run.jsonl must reject.
    off_boot = deepcopy(boot)
    off_path = (tmp_path / boot["state"]["records"]).parent.parent / "off" / "run.jsonl"
    off_boot["state"]["records"] = str(off_path.relative_to(tmp_path))
    off_boot["state"]["records_sha256"] = linux.digest(off_path)
    campaign.write_text(
        json.dumps(
            dict(
                version=1,
                target="qemu-virt",
                libcs=["musl"],
                state_mode="paired",
                boots=[off_boot],
            )
        )
    )
    off_summary = linux.verify_campaign(campaign)
    assert off_summary["status"] == "fail" and any(
        "must reference on/run.jsonl" in err for err in off_summary["errors"]
    ), off_summary["errors"]

    # B6: truncate the on-leg console gzip payload while keeping receipt hash matching.
    import base64
    import gzip

    on_dir = (tmp_path / boot["state"]["records"]).parent
    raw_on = (on_dir / "run.jsonl").read_bytes()
    truncated = gzip.compress(raw_on)[:-12]
    encoded = base64.b64encode(truncated).decode("ascii")
    chunks = [encoded[i : i + 64] for i in range(0, len(encoded), 64)]
    bad_console = "".join(
        [
            "OpenSBI v1.9\n",
            f"Linux version {qemu.kernel.KERNEL_RELEASE}\n",
            f"FDT {'a' * 64}  /sys/firmware/fdt\n",
            *[f"Q1 {idx} {chunk}\n" for idx, chunk in enumerate(chunks, start=1)],
            f"COUNT {len(chunks)}\n",
            f"END {linux.hashlib.sha256(raw_on).hexdigest()}  /tmp/data\n",
            "exit=0\n",
            "reboot: Power down\n",
        ]
    ).encode("utf-8")
    (on_dir / "console").write_bytes(bad_console)
    receipt = json.loads((on_dir / "receipt.json").read_text())
    receipt["logs"]["console"] = linux.digest(on_dir / "console")
    (on_dir / "receipt.json").write_bytes(qemu.canonical(receipt))
    campaign.write_text(
        json.dumps(
            dict(
                version=1,
                target="qemu-virt",
                libcs=["musl"],
                state_mode="paired",
                boots=[boot],
            )
        )
    )
    gz_summary = linux.verify_campaign(campaign)
    assert gz_summary["status"] == "fail" and any(
        "Compressed file ended" in err for err in gz_summary["errors"]
    ), gz_summary["errors"]

    # Exercise the CLI entrypoint in a fresh subprocess with only images/bundle/cell stubbed.
    images_dir = tmp_path / "_images"
    cli = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import pathlib, runpy, sys;"
                f"sys.path.insert(0, {str(linux.ROOT / 'tests')!r});"
                "import rva23_linux as lx, rva23_qemu as q;"
                f"q.IMAGE = pathlib.Path({str(images_dir)!r});"
                f"q.kernel.kernel_image = lambda: pathlib.Path({str(images_dir / 'Image-debian')!r});"
                "q.bundle = lambda m: (lx._load_strict_json(m), lx._load_strict_json(m.parent / 'audit.json'));"
                "real_cell = q.cell;"
                "q.cell = lambda r, e, l, t: real_cell(r, e, l, t) if r['stage'] == 'policy' else None;"
                f"sys.argv = [{str(linux.ROOT / 'tests/rva23_linux.py')!r}, 'verify-campaign', '--campaign', {str(campaign)!r}];"
                f"runpy.run_path({str(linux.ROOT / 'tests/rva23_linux.py')!r}, run_name='__main__')"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert cli.returncode == 1 and not cli.stderr, cli.stderr
    parsed = json.loads(cli.stdout)
    assert parsed["status"] == "fail" and any(
        "Compressed file ended" in err for err in parsed["errors"]
    ), parsed


def test_campaign_paired_off_provenance_and_empty_leg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Paired mode catches off-leg root/firmware drift and empty transcripts as JSON fail."""
    import rva23_qemu as qemu

    _patch_campaign_state(monkeypatch, qemu)
    for case, kwargs, match in (
        ("off-root", dict(off_root_hex="99"), "exec/state root mismatch"),
        ("off-fw", dict(off_firmware_hex="99"), "exec/state firmware mismatch"),
        ("off-root-obj", dict(off_root_hex={"a": 1}), "exec/state root mismatch"),
        ("off-fw-bool", dict(off_firmware_hex=True), "exec/state firmware mismatch"),
        ("empty-off", dict(empty_leg="off"), "has zero records"),
    ):
        case_dir = tmp_path / case
        slot_dir = case_dir / "musl-1"
        exec_dir = slot_dir / "exec"
        state_dir = slot_dir / "state"
        exec_dir.mkdir(parents=True)
        state_dir.mkdir(parents=True)
        exec_manifest, exec_rows = fixture_records(exec_dir)
        exec_rows[0]["root"] = "01"
        exec_rows[0]["firmware"] = "03"
        exec_records = exec_dir / "run.jsonl"
        exec_records.write_text("".join(json.dumps(r) + "\n" for r in exec_rows))
        audit_path = state_dir / "audit.json"
        audit_path.write_text("{}")
        state_manifest = state_dir / "build.json"
        state_records = _build_synthetic_pair(
            case_dir,
            slot_dir,
            state_dir,
            state_manifest,
            audit_path,
            monkeypatch,
            qemu,
            "musl",
            _slot_nonce(1),
            **kwargs,
        )
        boot = dict(
            slot="musl-1",
            libc="musl",
            boot_id=_slot_boot_id(1),
            nonce=_slot_nonce(1),
            exec=dict(
                manifest=str(exec_manifest.relative_to(case_dir)),
                manifest_sha256=linux.digest(exec_manifest),
                records=str(exec_records.relative_to(case_dir)),
                records_sha256=linux.digest(exec_records),
            ),
            state=dict(
                manifest=str(state_manifest.relative_to(case_dir)),
                manifest_sha256=linux.digest(state_manifest),
                audit_sha256=linux.digest(audit_path),
                records=str(state_records.relative_to(case_dir)),
                records_sha256=linux.digest(state_records),
            ),
        )
        campaign = case_dir / "campaign.json"
        campaign.write_text(
            json.dumps(
                dict(
                    version=1,
                    target="qemu-virt",
                    libcs=["musl"],
                    state_mode="paired",
                    boots=[boot],
                )
            )
        )
        summary = linux.verify_campaign(campaign)
        assert summary["status"] == "fail" and any(
            match in err for err in summary["errors"]
        ), (case, summary["errors"])


def test_campaign_cli_malformed_manifest_returns_json_fail(tmp_path: Path) -> None:
    """A non-object manifest must emit a JSON fail summary and exit 1 (no traceback)."""
    exec_manifest = tmp_path / "exec.json"
    exec_manifest.write_text("[]")
    exec_records = tmp_path / "exec.jsonl"
    exec_records.write_text("{}\n")
    state_manifest = tmp_path / "state.json"
    state_manifest.write_text("{}")
    state_records = tmp_path / "state.jsonl"
    state_records.write_text("{}\n")
    audit = tmp_path / "audit.json"
    audit.write_text("{}")
    campaign = tmp_path / "campaign.json"
    campaign.write_text(
        json.dumps(
            dict(
                version=1,
                target="x3-rva23-non-h",
                libcs=["musl"],
                state_mode="single-boot",
                boots=[
                    dict(
                        slot="musl-1",
                        libc="musl",
                        boot_id=_slot_boot_id(1),
                        nonce=_slot_nonce(1),
                        exec=dict(
                            manifest="exec.json",
                            manifest_sha256=linux.digest(exec_manifest),
                            records="exec.jsonl",
                            records_sha256=linux.digest(exec_records),
                        ),
                        state=dict(
                            manifest="state.json",
                            manifest_sha256=linux.digest(state_manifest),
                            audit_sha256=linux.digest(audit),
                            records="state.jsonl",
                            records_sha256=linux.digest(state_records),
                        ),
                    )
                ],
            )
        )
    )
    cli = subprocess.run(
        [
            sys.executable,
            str(linux.ROOT / "tests/rva23_linux.py"),
            "verify-campaign",
            "--campaign",
            str(campaign),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert cli.returncode == 1 and not cli.stderr, cli.stderr
    parsed = json.loads(cli.stdout)
    assert parsed["status"] == "fail" and any(
        "must be an object" in err for err in parsed["errors"]
    ), parsed


@pytest.mark.parametrize(
    "fault,expected_error",
    [
        ("reused-boot-id", "reused boot_id"),
        ("reused-nonce", "reused nonce"),
        ("reused-exec-records", "reused exec records digest"),
        ("reserialized-exec-records", "reused canonical exec records"),
        ("reused-state-records", "reused state records digest"),
        ("duplicate-exec-errno-key", "duplicate JSON key 'exec_errno'"),
        ("target-mode-mismatch", "campaign target/state_mode mismatch"),
        ("non-string-root-object", "guest provenance"),
        ("bool-firmware-true", "guest provenance"),
        ("bad-exec-manifest-sha", "exec.manifest sha256 mismatch"),
        ("bad-state-manifest-sha", "state.manifest sha256 mismatch"),
        ("bad-audit-sha", "state.audit sha256 mismatch"),
        ("bad-records-sha", "exec.records sha256 mismatch"),
        ("libc-mismatch", "unexpected libc"),
        ("missing-second-boot", "expected slots"),
        ("wrong-slot-name", "expected slots"),
        ("zero-exec-records", "has zero records"),
        ("cross-root-mismatch", "exec/state root mismatch"),
        ("unknown-top-key", "campaign keys mismatch"),
        ("duplicate-json-key", "duplicate JSON key"),
    ],
)
def test_campaign_rejects_faults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, expected_error: str
) -> None:
    """Campaign verification fails closed on reuse, digest drift, schema and empty data."""
    import rva23_qemu as qemu

    _patch_campaign_state(monkeypatch, qemu)
    boots = [
        _make_campaign_slot(
            tmp_path,
            monkeypatch,
            qemu,
            f"musl-{i}",
            "musl",
            _slot_boot_id(i),
            _slot_nonce(i),
            slot_index=i,
        )
        for i in (1, 2)
    ]
    doc: dict[str, Any] = dict(
        version=1,
        target="x3-rva23-non-h",
        libcs=["musl"],
        state_mode="single-boot",
        boots=boots,
    )
    campaign = tmp_path / "campaign.json"
    if fault == "reused-boot-id":
        boots[1]["boot_id"] = boots[0]["boot_id"]
    elif fault == "reused-nonce":
        boots[1]["nonce"] = boots[0]["nonce"]
    elif fault == "reused-exec-records":
        src = tmp_path / boots[0]["exec"]["records"]
        dst = tmp_path / boots[1]["exec"]["records"]
        shutil.copyfile(src, dst)
        boots[1]["exec"]["records_sha256"] = linux.digest(dst)
    elif fault == "reserialized-exec-records":
        src = tmp_path / boots[0]["exec"]["records"]
        dst = tmp_path / boots[1]["exec"]["records"]
        rows = [json.loads(line) for line in src.read_text().splitlines()]
        dst.write_text(
            "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows)
        )
        boots[1]["exec"]["records_sha256"] = linux.digest(dst)
    elif fault == "reused-state-records":
        src = tmp_path / boots[0]["state"]["records"]
        dst = tmp_path / boots[1]["state"]["records"]
        shutil.copyfile(src, dst)
        boots[1]["state"]["records_sha256"] = linux.digest(dst)
    elif fault == "duplicate-exec-errno-key":
        dst = tmp_path / boots[0]["exec"]["records"]
        raw = dst.read_text().replace(
            '"exec_errno": 2', '"exec_errno": 13, "exec_errno": 2', 1
        )
        dst.write_text(raw)
        boots[0]["exec"]["records_sha256"] = linux.digest(dst)
    elif fault == "target-mode-mismatch":
        doc["target"] = "qemu-virt"
    elif fault == "non-string-root-object":
        for path, key in (
            (tmp_path / boots[0]["exec"]["records"], "exec"),
            (tmp_path / boots[0]["state"]["records"], "state"),
        ):
            lines = [json.loads(line) for line in path.read_text().splitlines()]
            if key == "exec":
                lines[0]["root"] = {"a": 1}
            else:
                lines[0]["platform"]["root"] = {"a": 1}
            path.write_text("".join(json.dumps(r) + "\n" for r in lines))
            boots[0][key]["records_sha256"] = linux.digest(path)
    elif fault == "bool-firmware-true":
        for path, key in (
            (tmp_path / boots[0]["exec"]["records"], "exec"),
            (tmp_path / boots[0]["state"]["records"], "state"),
        ):
            lines = [json.loads(line) for line in path.read_text().splitlines()]
            if key == "exec":
                lines[0]["firmware"] = True
            else:
                lines[0]["platform"]["firmware"] = True
            path.write_text("".join(json.dumps(r) + "\n" for r in lines))
            boots[0][key]["records_sha256"] = linux.digest(path)
    elif fault == "bad-exec-manifest-sha":
        boots[0]["exec"]["manifest_sha256"] = "0" * 64
    elif fault == "bad-state-manifest-sha":
        boots[0]["state"]["manifest_sha256"] = "0" * 64
    elif fault == "bad-audit-sha":
        boots[0]["state"]["audit_sha256"] = "0" * 64
    elif fault == "bad-records-sha":
        boots[0]["exec"]["records_sha256"] = "0" * 64
    elif fault == "libc-mismatch":
        boots[1]["libc"] = "glibc"
    elif fault == "missing-second-boot":
        doc["boots"] = boots[:1]
    elif fault == "wrong-slot-name":
        boots[1]["slot"] = "musl-3"
    elif fault == "zero-exec-records":
        dst = tmp_path / boots[0]["exec"]["records"]
        dst.write_text("")
        boots[0]["exec"]["records_sha256"] = linux.digest(dst)
    elif fault == "cross-root-mismatch":
        dst = tmp_path / boots[0]["state"]["records"]
        lines = [json.loads(line) for line in dst.read_text().splitlines()]
        lines[0]["platform"]["root"] = "99"
        dst.write_text("".join(json.dumps(r) + "\n" for r in lines))
        boots[0]["state"]["records_sha256"] = linux.digest(dst)
    elif fault == "unknown-top-key":
        doc["extra"] = 1
    if fault == "duplicate-json-key":
        campaign.write_text('{"version":1,"version":1}')
    else:
        campaign.write_text(json.dumps(doc))
    summary = linux.verify_campaign(campaign)
    assert summary["status"] == "fail" and any(
        expected_error in err for err in summary["errors"]
    ), summary["errors"]


def test_deployed_state_vtype(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hardware and stock QEMU fixtures differ only in the e32 lambda code."""
    import rva23_qemu as qemu
    from fpga.common.zvvm import SWITCHES

    for key in SWITCHES:
        monkeypatch.delenv(key, raising=False)
    assert linux.deployed_matrix_state()
    for index in range(3):
        raw = bytearray(qemu.owner_bytes(index))
        raw[31] |= 0x10
        assert qemu.owner_bytes(index, matrix_state=True) == raw
    for key in SWITCHES:
        monkeypatch.setenv(key, "0")
    assert not linux.deployed_matrix_state()
